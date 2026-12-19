#!/usr/bin/env python3
"""
MeshDash - the graphical dashboard interface for MeshHop.

Draws straight to the screen with pygame/SDL over KMS/DRM (no desktop needed) and
reuses MeshHop's radio engine, so both interfaces behave the same on the mesh.

Keys
  F1 Home   F2 Chat   F3 Nodes   F4 Map   F5 Radio   F6 System
  Enter send   Up/Down change conversation   PgUp/PgDn scroll   Esc clear
  Ctrl+A send advert   F12 save a screenshot   /help in chat for commands
Mouse: click tiles, conversations, nodes and buttons; wheel scrolls; drag/wheel on the map.
"""

import array
import asyncio
import collections
import glob
import re
import datetime
import json
import math
import os
import queue
import subprocess
import sys
import threading
import time
import urllib.request

os.environ.setdefault("SDL_VIDEODRIVER", "kmsdrm")
os.environ.setdefault("SDL_RENDER_DRIVER", "opengles2")  # Pi has GLES only; the desktop-GL default gives a black screen
os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")

import pygame  # noqa: E402
import pygame.gfxdraw  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import meshhop as core  # noqa: E402
import mapdata  # noqa: E402
from meshhop import CFG, DATA_DIR, EventType, clean, dlog, log, log_flush  # noqa: E402

# ------------------------------------------------------------------ theme ---
BG_TOP, BG_BOT = (9, 8, 28), (30, 12, 62)
PANEL = (24, 20, 58, 215)
PANEL_HI = (40, 32, 92, 235)
TEXT, DIM, FAINT = (232, 236, 255), (150, 150, 200), (127, 125, 174)
CYAN, MAGENTA, PURPLE = (40, 220, 255), (255, 70, 205), (160, 100, 255)
GREEN, AMBER, RED, BLUE = (70, 245, 150), (255, 190, 70), (255, 85, 100), (80, 140, 255)
NAME_COLORS = [CYAN, MAGENTA, GREEN, AMBER, (255, 140, 90), (140, 200, 255), (220, 160, 255)]
GRID = (120, 100, 255, 14)                  # background grid lines
INK = (10, 8, 30)                           # search box, map label halo
FIELD_BG = (8, 6, 24, 220)                  # text fields in sheets
BACKING = (14, 11, 38, 235)                 # pills over the map
SHADE = (10, 8, 30, 200)
BUBBLE_IN, BUBBLE_OUT = (42, 36, 96, 235), (110, 50, 190, 235)
INPUT_BG = (12, 10, 34, 240)
MAP_SHADE = (12, 8, 40, 70)                 # darkens online map tiles to fit the theme
TILE_BLANK, TILE_EDGE = (20, 18, 48), (60, 50, 120)

# Themes: "normal" is the colours above. "dark" swaps the navy/purple surfaces for near-black and greys
# (accent colours stay). "night" is dark with the whole screen turned dim red, for low light.
THEME_NAMES = {"normal": "Normal", "dark": "Dark", "night": "Night (red)", "tokyo": "Tokyo Night", "nord": "Nord",
               "gruvbox": "Gruvbox", "rose": "Rose Pine", "green": "Green phosphor", "amber": "Amber terminal",
               "light": "Sunlight (light)"}
_NORMAL = {k: v for k, v in dict(globals()).items() if k.isupper() and isinstance(v, tuple)}
_DARK = dict(BG_TOP=(0, 0, 0), BG_BOT=(9, 9, 12), PANEL=(15, 15, 19, 228), PANEL_HI=(25, 25, 31, 240),
             TEXT=(222, 224, 230), DIM=(142, 142, 152), FAINT=(122, 122, 131), GRID=(255, 255, 255, 6),
             INK=(6, 6, 8), FIELD_BG=(7, 7, 9, 228), BACKING=(12, 12, 15, 235), SHADE=(6, 6, 8, 205),
             BUBBLE_IN=(32, 32, 38, 235), BUBBLE_OUT=(58, 40, 104, 235), INPUT_BG=(9, 9, 11, 240),
             MAP_SHADE=(0, 0, 0, 120), TILE_BLANK=(14, 14, 17), TILE_EDGE=(40, 40, 48))


def _red(c):
    """A colour as the night theme's dim red (same brightness, red only), keeping any alpha."""
    lum = 0.30 * c[0] + 0.59 * c[1] + 0.11 * c[2]
    out = (int(lum * 235 / 255), int(lum * 34 / 255), int(lum * 22 / 255))
    return out + tuple(c[3:])


def _lum(c):
    f = lambda v: (v / 255 / 12.92) if v / 255 <= 0.03928 else (((v / 255) + 0.055) / 1.055) ** 2.4  # noqa: E731
    return 0.2126 * f(c[0]) + 0.7152 * f(c[1]) + 0.0722 * f(c[2])


def _cr(a, b):
    la, lb = _lum(a), _lum(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


def _mix(a, b, k):
    return tuple(int(a[i] + (b[i] - a[i]) * k) for i in range(3))


def _legible(c, bgs, toward, need=4.6):
    """Nudge a colour toward `toward` (the text colour) until it reads on every background in bgs."""
    for i in range(24):
        if all(_cr(c, b) >= need for b in bgs):
            break
        c = _mix(c, toward, 0.08)
    return c


def _theme(top, bot, panel, text, dim, accents, bubin, bubout, light=False):
    """A full colour set from a handful of colours; text and accents are nudged until they pass 4.5:1 on the panels."""
    cy, mg, pu, gr, am, rd, bl = accents
    hi = _mix(panel, text, 0.10)
    bgs = [panel, top, bot, hi]
    ink = text if not light else text
    fix = lambda c: _legible(c, bgs, ink)  # noqa: E731
    out = dict(BG_TOP=top, BG_BOT=bot, PANEL=panel + (215,), PANEL_HI=hi + (235,), TEXT=text, DIM=fix(dim),
               FAINT=_legible(_mix(dim, panel, 0.25), bgs, text), CYAN=fix(cy), MAGENTA=fix(mg), PURPLE=fix(pu),
               GREEN=fix(gr), AMBER=fix(am), RED=fix(rd), BLUE=fix(bl),
               GRID=(text + (16,)) if light else (text + (12,)), INK=top, FIELD_BG=top + (228,), BACKING=bot + (235,),
               SHADE=top + (205,), BUBBLE_IN=bubin + (235,), BUBBLE_OUT=bubout + (235,), INPUT_BG=top + (240,),
               MAP_SHADE=(top + (60,)) if light else (top + (95,)), TILE_BLANK=_mix(top, panel, 0.5),
               TILE_EDGE=_mix(panel, text, 0.22))
    return out


_EXTRA = {
    "tokyo": _theme((26, 27, 38), (22, 22, 30), (36, 40, 59), (192, 202, 245), (130, 136, 170),
                    [(125, 207, 255), (187, 154, 247), (157, 124, 216), (158, 206, 106), (224, 175, 104), (247, 118, 142),
                     (122, 162, 247)], (41, 46, 66), (61, 89, 161)),
    "nord": _theme((46, 52, 64), (36, 41, 51), (59, 66, 82), (236, 239, 244), (167, 176, 192),
                   [(136, 192, 208), (180, 142, 173), (129, 161, 193), (163, 190, 140), (235, 203, 139), (191, 97, 106),
                    (94, 129, 172)], (67, 76, 94), (76, 100, 140)),
    "gruvbox": _theme((40, 40, 40), (29, 32, 33), (60, 56, 54), (235, 219, 178), (168, 153, 132),
                      [(131, 165, 152), (211, 134, 155), (177, 98, 134), (184, 187, 38), (250, 189, 47), (251, 73, 52),
                       (69, 133, 136)], (80, 73, 69), (111, 66, 84)),
    "rose": _theme((25, 23, 36), (18, 16, 28), (38, 35, 58), (224, 222, 244), (144, 140, 170),
                   [(156, 207, 216), (235, 111, 146), (196, 167, 231), (156, 207, 190), (246, 193, 119), (235, 111, 146),
                    (110, 160, 200)], (49, 46, 72), (86, 60, 110)),
    "green": _theme((2, 10, 4), (0, 6, 2), (6, 32, 13), (157, 255, 174), (79, 191, 104),
                    [(51, 255, 102), (200, 255, 74), (90, 220, 120), (51, 255, 102), (200, 255, 74), (255, 120, 60),
                     (60, 200, 160)], (8, 44, 18), (14, 80, 30)),
    "amber": _theme((15, 8, 0), (8, 4, 0), (36, 19, 0), (255, 192, 77), (184, 138, 46),
                    [(255, 176, 0), (255, 138, 0), (255, 208, 112), (255, 208, 112), (255, 138, 0), (255, 90, 50),
                     (230, 160, 60)], (52, 28, 0), (96, 52, 0)),
    "light": _theme((238, 240, 246), (226, 230, 240), (255, 255, 255), (20, 22, 31), (74, 79, 99),
                    [(0, 115, 170), (176, 32, 120), (110, 50, 200), (10, 122, 61), (168, 90, 0), (200, 30, 50),
                     (27, 92, 255)], (226, 230, 242), (200, 214, 255), light=True),
}
_EXTRA_NAMES = {"tokyo": [(125, 207, 255), (187, 154, 247), (158, 206, 106), (224, 175, 104), (247, 118, 142), (122, 162, 247), (157, 124, 216)]}


_NIGHT = {k: _red(v) for k, v in {**_NORMAL, **_DARK}.items()}
_NAME_COLORS = list(NAME_COLORS)


# Looks: "classic" is the original neon panels; "glass" is a soft, translucent, rounded look; "minimal" is flat and
# light on memory and CPU (no map pictures or zoom animation).
SKINS = {"classic": "Classic", "glass": "Modern glass", "minimal": "Minimal"}
SKIN = "classic"


# Home layouts: (label, columns, rows, [(tile, col, row, columns wide, rows tall)])
LAYOUTS = {
    # 9 rows: the Nodes tile is 2 rows tall and System 4, so System has room for a bar per CPU core
    "current": ("Current", 4, 9, [("clock", 0, 0, 2, 3), ("battery", 2, 0, 1, 3), ("signal", 3, 0, 1, 3),
                                  ("messages", 0, 3, 2, 3), ("nearby", 2, 3, 1, 6), ("nodes", 3, 3, 1, 2),
                                  ("radio", 0, 6, 1, 3), ("traffic", 1, 6, 1, 3), ("system", 3, 5, 1, 4)]),
    "modern": ("Modern bento", 4, 3, [("clock", 0, 0, 2, 2), ("messages", 2, 0, 2, 2), ("signal", 0, 2, 1, 1),
                                      ("nodes", 1, 2, 1, 1), ("radio", 2, 2, 1, 1), ("system", 3, 2, 1, 1)]),
    "messages": ("Messages first", 4, 3, [("clock", 0, 0, 3, 1), ("signal", 3, 0, 1, 1), ("messages", 0, 1, 3, 2),
                                          ("nodes", 3, 1, 1, 1), ("system", 3, 2, 1, 1)]),
    "quiet": ("Quiet", 5, 3, [("clock", 0, 0, 5, 1), ("messages", 0, 1, 3, 2), ("nodes", 3, 1, 2, 2)]),
    "wall": ("Wall display", 3, 5, [("clock", 0, 0, 3, 3), ("messages", 0, 3, 1, 2), ("nodes", 1, 3, 1, 2),
                                    ("signal", 2, 3, 1, 2)]),
}


def set_theme_colors(name):
    """Point the colour constants at a theme's values (everything reads them when it draws).
    Night is a red palette rather than a filter over each frame, so it costs nothing extra to draw
    (the old full-screen filter made a Pi 3 lag)."""
    globals().update(_NORMAL)
    NAME_COLORS[:] = _NAME_COLORS
    if name == "dark":
        globals().update(_DARK)
    elif name in _EXTRA:
        globals().update(_EXTRA[name])
        d = _EXTRA[name]
        NAME_COLORS[:] = [d[k] for k in ("CYAN", "MAGENTA", "GREEN", "AMBER", "BLUE", "PURPLE", "RED")]
    elif name == "night":
        globals().update(_NIGHT)
        NAME_COLORS[:] = [_red(c) for c in _NAME_COLORS]

FONT_DIR = "/usr/share/fonts/truetype"
SANS = [f"{FONT_DIR}/dejavu/DejaVuSans.ttf"]
BOLD = [f"{FONT_DIR}/dejavu/DejaVuSans-Bold.ttf"]
MONO = [f"{FONT_DIR}/dejavu/DejaVuSansMono.ttf"]
FALLBACKS = [f"{FONT_DIR}/noto/NotoSansSymbols2-Regular.ttf", f"{FONT_DIR}/noto/NotoSansSymbols-Regular.ttf",
             f"{FONT_DIR}/noto/NotoSans-Regular.ttf", f"{FONT_DIR}/freefont/FreeSerif.ttf"]
EMOJI = f"{FONT_DIR}/noto/NotoColorEmoji.ttf"

SCREENS = ["home", "chat", "nodes", "map", "radio", "system", "outpost", "settings", "flasher"]
LABELS = {"home": "Home", "chat": "Chat", "nodes": "Nodes", "map": "Map", "radio": "Radio", "system": "System", "outpost": "Outpost", "settings": "Settings", "flasher": "Flasher"}
TILE_URL = CFG.get("map_tiles", "https://tile.openstreetmap.org/{z}/{x}/{y}.png")
TILE_DIR = os.path.join(DATA_DIR, "tiles")
UA = "MeshHop/1.0 (personal MeshCore terminal; Raspberry Pi)"


def first(paths):
    return next((p for p in paths if os.path.exists(p)), None)


# ------------------------------------------------------------------ text ---
class Font:
    """A font with per-character fallback (symbols, colour emoji) and a render cache."""
    _emoji = None

    def __init__(self, paths, px):
        self.px = px
        self.main = pygame.font.Font(first(paths), px)
        self.fbs = [pygame.font.Font(p, px) for p in FALLBACKS if os.path.exists(p)]
        self.support = {}
        self.cache = collections.OrderedDict()
        if Font._emoji is None:
            try:
                Font._emoji = pygame.font.Font(EMOJI, 109) if os.path.exists(EMOJI) else False
            except Exception:
                Font._emoji = False

    def which(self, ch):
        w = self.support.get(ch)
        if w is not None:
            return w
        w = -2
        if ord(ch) > 0xFFFF:
            # pygame can't measure astral-plane characters, but the emoji font renders them
            w = -1 if Font._emoji else -2
        elif ch.isspace() or self._has(self.main, ch):
            w = 0
        else:
            for i, f in enumerate(self.fbs):
                if self._has(f, ch):
                    w = i + 1
                    break
            if w == -2 and Font._emoji and self._has(Font._emoji, ch):
                w = -1
        self.support[ch] = w
        return w

    @staticmethod
    def _has(font, ch):
        try:
            m = font.metrics(ch)
            return bool(m) and m[0] is not None
        except Exception:
            return False

    def render(self, text, color):
        key = (text, color)
        s = self.cache.get(key)
        if s is not None:
            self.cache.move_to_end(key)
            return s
        s = self._render(text, color)
        self.cache[key] = s
        if len(self.cache) > 2500:
            self.cache.popitem(last=False)
        return s

    def _render(self, text, color):
        text = text or " "
        runs, cur, buf = [], None, ""
        for ch in text:
            if 0xFE00 <= ord(ch) <= 0xFE0F or ord(ch) == 0x200D:
                continue  # variation selectors / joiners
            w = self.which(ch)
            if w != cur and buf:
                runs.append((cur, buf))
                buf = ""
            cur = w
            buf += ch if w != -2 else "□"
        if buf:
            runs.append((cur, buf))
        if len(runs) == 1 and runs[0][0] in (0, -2):
            return self.main.render(runs[0][1], True, color)
        parts = []
        h = self.main.get_linesize()
        for w, t in runs:
            if w == -1:
                for ch in t:
                    try:
                        e = Font._emoji.render(ch, True, color)
                        sc = h / max(1, e.get_height())
                        parts.append(pygame.transform.smoothscale(e, (max(1, int(e.get_width() * sc)), h)))
                    except Exception:
                        parts.append(self.main.render("□", True, color))
            else:
                f = self.main if w in (0, -2) else self.fbs[w - 1]
                parts.append(f.render(t, True, color))
        width = sum(p.get_width() for p in parts)
        out = pygame.Surface((max(1, width), h), pygame.SRCALPHA)
        x = 0
        for p in parts:
            out.blit(p, (x, (h - p.get_height()) // 2))
            x += p.get_width()
        return out

    def width(self, text):
        return self.render(text, TEXT).get_width()


# ------------------------------------------------------------------ engine ---
class Engine(core.App):
    """MeshHop's radio engine without the curses screen."""

    def __init__(self):
        super().__init__(None)
        self.last_in = None
        self.flash_t = 0

    def draw(self):  # called by power(); nothing to draw here
        self.dirty = True

    def beep(self):
        self.flash_t = time.time()

    def add_msg(self, conv, who, text, direction, **kw):
        m = super().add_msg(conv, who, text, direction, **kw)
        hidden_rc = direction == "in" and conv.kind == "dm" and not self.rc_opt(conv.key, "show") and self.is_rc(text)
        if hidden_rc and kw.get("persist", True) and self.rc_opt(conv.key, "beep") and self.sound_on() \
                and not self.is_muted(conv.key) and getattr(self, "chime", None):
            self.chime(self.RC_SOUND)                 # just a beep: no pop-up, no unread
        if direction == "in" and not hidden_rc:
            self.last_in = (conv, m, time.time())
            if kw.get("persist", True) and self.sound_on() and not self.is_muted(conv.key):
                chime = getattr(self, "chime", None)
                if chime:
                    chime(self.sound_for(conv.key, conv.kind))
        return m


class Sound:
    """Message chimes through the monitor's HDMI speakers (falls back to the Pi's default output)."""

    def __init__(self):
        self.ok, self.snd, self.last = None, {}, 0.0

    @staticmethod
    def hdmi_device():
        for eld in sorted(glob.glob("/proc/asound/card*/eld#*")):     # the HDMI port with a monitor on it
            try:
                txt = open(eld).read()        # vc4 lists the monitor's name; others say monitor_present 1
                if not (re.search(r"monitor_present\s+1", txt) or re.search(r"monitor_name\s+\S", txt)):
                    continue
                cid = open(os.path.join(os.path.dirname(eld), "id")).read().strip()
                return f"hdmi:CARD={cid},DEV=0"
            except OSError:
                continue
        return None

    def start(self):
        if self.ok is not None:
            return self.ok
        self.ok = False
        try:
            dev = self.hdmi_device()
            if dev and "AUDIODEV" not in os.environ:
                os.environ["AUDIODEV"] = dev
            os.environ.setdefault("SDL_AUDIODRIVER", "alsa")
            pygame.mixer.init(48000, -16, 2, 1024)
            for sid in ("chirp", "blip"):                  # the defaults first, the rest in the background
                self.get(sid)
            self.ok = True
            log(f"message sounds ready ({os.environ.get('AUDIODEV', 'default output')})")
            threading.Thread(target=lambda: [self.get(k) for k, _, _ in core.SOUNDS], daemon=True).start()
        except Exception as e:
            log(f"message sounds unavailable: {e}")
        return self.ok

    def get(self, sid):
        sid = {"dm": "chirp", "ch": "blip"}.get(sid, sid)
        if sid not in self.snd:
            notes = next((n for k, _, n in core.SOUNDS if k == sid), None) or core.SOUNDS[0][2]
            self.snd[sid] = pygame.mixer.Sound(buffer=self.render(notes))
        return self.snd[sid]

    @staticmethod
    def render(notes, vol=0.3, rate=48000):
        """Notes -> 16-bit stereo PCM. Bell notes keep ringing under the next note."""
        total = sum(d for _, _, d, _ in notes)
        tail = max([0.0] + [max(0.0, 0.7 - d) for f, _, d, w in notes if w == "bell" and f])
        n_all = int(rate * (total + tail)) + 1
        try:
            import numpy as np
        except ImportError:
            np = None
        if np is not None:
            out = np.zeros(n_all)
            pos = 0
            for f0, f1, d, w in notes:
                n = int(rate * d)
                if f0:
                    ring = int(rate * max(d, 0.7)) if w == "bell" else n
                    t = np.arange(ring) / rate
                    frac = np.minimum(1.0, np.arange(ring) / max(1, n))
                    freq = f0 + (f1 - f0) * frac
                    ph = 2 * np.pi * np.cumsum(freq) / rate
                    if w == "tri":
                        x = 2 / np.pi * np.arcsin(np.sin(ph))
                    elif w == "square":
                        x = np.tanh(4 * np.sin(ph)) * 0.55
                    elif w == "bell":
                        x = np.sin(ph) + 0.35 * np.sin(2.76 * ph) * np.exp(-t * 9)
                    else:
                        x = np.sin(ph)
                    att = np.minimum(1.0, np.arange(ring) / (rate * 0.006))
                    env = att * (np.exp(-t * 4.5 / max(d, 0.25)) if w == "bell" else (1 - np.arange(ring) / ring) ** 1.6)
                    out[pos:pos + ring] += x * env
                pos += n
            pcm = (np.clip(out * vol, -1, 1) * 32767).astype(np.int16)
            return np.repeat(pcm, 2).tobytes()
        out = [0.0] * n_all
        pos = 0
        for f0, f1, d, w in notes:
            n = int(rate * d)
            if f0:
                ring = int(rate * max(d, 0.7)) if w == "bell" else n
                ph = 0.0
                for i in range(ring):
                    t = i / rate
                    ph += 2 * math.pi * (f0 + (f1 - f0) * min(1.0, i / max(1, n))) / rate
                    if w == "tri":
                        x = 2 / math.pi * math.asin(math.sin(ph))
                    elif w == "square":
                        x = math.tanh(4 * math.sin(ph)) * 0.55
                    elif w == "bell":
                        x = math.sin(ph) + 0.35 * math.sin(2.76 * ph) * math.exp(-t * 9)
                    else:
                        x = math.sin(ph)
                    env = min(1.0, i / (rate * 0.006)) * (math.exp(-t * 4.5 / max(d, 0.25)) if w == "bell"
                                                          else (1 - i / ring) ** 1.6)
                    out[pos + i] += x * env
            pos += n
        buf = array.array("h")
        for v in out:
            v = int(max(-1.0, min(1.0, v * vol)) * 32767)
            buf.append(v)
            buf.append(v)
        return buf.tobytes()

    def play(self, sid):
        if time.time() - self.last < 1.2 or not self.start():    # a burst of messages makes one sound
            return
        self.last = time.time()
        try:
            self.get(sid).play()
        except Exception as e:
            log(f"sound failed: {e}")

    def preview(self, sid):
        """Play a sound right now (picking one in the sound sheet)."""
        if not self.start():
            return False
        try:
            pygame.mixer.stop()
            self.get(sid).play()
            self.last = time.time()
            return True
        except Exception as e:
            log(f"sound failed: {e}")
            return False

# ------------------------------------------------------------------ helpers ---


def lipo_pct(mv):
    if not mv:
        return None
    v = mv / 1000 if mv > 100 else mv
    return max(0, min(100, int((v - 3.3) / 0.9 * 100)))


def sun_times(lat, lon, day):
    """Sunrise/sunset (local datetimes) - NOAA approximation, good to a couple of minutes."""
    r, d = math.radians, math.degrees
    n = day.timetuple().tm_yday
    lng_h = lon / 15

    def calc(rising):
        t = n + ((6 if rising else 18) - lng_h) / 24
        m = 0.9856 * t - 3.289
        lon_sun = (m + 1.916 * math.sin(r(m)) + 0.020 * math.sin(r(2 * m)) + 282.634) % 360
        ra = d(math.atan(0.91764 * math.tan(r(lon_sun)))) % 360
        ra = (ra + (lon_sun // 90) * 90 - (ra // 90) * 90) / 15
        sin_dec = 0.39782 * math.sin(r(lon_sun))
        cos_dec = math.cos(math.asin(sin_dec))
        cos_h = (math.cos(r(90.833)) - sin_dec * math.sin(r(lat))) / (cos_dec * math.cos(r(lat)))
        if not -1 <= cos_h <= 1:
            return None
        h = (360 - d(math.acos(cos_h))) if rising else d(math.acos(cos_h))
        ut = (h / 15 + ra - 0.06571 * t - 6.622 - lng_h) % 24
        base = datetime.datetime(day.year, day.month, day.day, tzinfo=datetime.timezone.utc)
        res = (base + datetime.timedelta(hours=ut)).astimezone()
        # the time of day is right, but the UTC date can be a day off (e.g. a US sunset is after
        # midnight UTC): put it on the asked-for local day
        if res.date() < day:
            res += datetime.timedelta(days=1)
        elif res.date() > day:
            res -= datetime.timedelta(days=1)
        return res

    return calc(True), calc(False)


def tile_xy(lat, lon, z):
    n = 2 ** z
    x = (lon + 180) / 360 * n
    lat = max(-85.05, min(85.05, lat))
    y = (1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n
    return x, y


def xy_latlon(x, y, z):
    n = 2 ** z
    lon = x / n * 360 - 180
    lat = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / n))))
    return lat, lon


def name_color(name):
    return NAME_COLORS[sum(map(ord, name or "?")) % len(NAME_COLORS)]


# ------------------------------------------------------------------ tiles ---
class TileStore:
    """Map tiles: disk cache, polite background fetching, small in-memory cache."""

    def __init__(self):
        os.makedirs(TILE_DIR, exist_ok=True)
        self.mem = collections.OrderedDict()
        self.cap_m, self.cap_v = 160, 220            # picture caches (Performance panel's low-memory mode shrinks them)
        self.want = queue.Queue()
        self.stats = {"ok": 0, "fail": 0}
        self.done = queue.Queue()
        self.pending = set()
        self.offline_until = 0
        self.saving = None  # (done, total)
        for _ in range(2):
            threading.Thread(target=self._worker, daemon=True).start()
        # offline vector maps (downloaded regions), drawn in a separate process
        self.map_dir = os.path.join(DATA_DIR, "maps")
        os.makedirs(self.map_dir, exist_ok=True)
        self.vfiles, self.vsig, self.vscan = [], None, 0.0
        self.vmem = collections.OrderedDict()
        self.vpending, self.vmiss = set(), {}
        self.vdone = queue.Queue()
        self.vreq = queue.LifoQueue()  # newest request first: the view the user is looking at now
        self.workers = 0

    def _vworker(self):
        """Feeds one renderer process (mapdata.py serve), restarting it if it dies."""
        script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "mapdata.py")
        proc = None
        while True:
            key = self.vreq.get()
            try:
                if proc is None or proc.poll() is not None:
                    env = dict(os.environ, SDL_VIDEODRIVER="dummy", SDL_AUDIODRIVER="dummy")
                    proc = subprocess.Popen([sys.executable, script, "serve", self.map_dir], env=env,
                                            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                            stderr=open(os.path.join(DATA_DIR, "maprender.log"), "ab"))
                proc.stdin.write(f"{key[0]} {key[1]} {key[2]}\n".encode())
                proc.stdin.flush()
                head = json.loads(proc.stdout.readline())
                n = head["n"]
                rgb = proc.stdout.read(n) if n else b""
                if n and len(rgb) != n:
                    raise IOError("short read")
                self.vdone.put((key, (rgb, head["labels"]) if n else None))
            except Exception as e:
                log(f"map renderer: {e!r}")
                try:
                    proc.kill()
                except Exception:
                    pass
                proc = None
                self.vdone.put((key, None))
                time.sleep(1)

    def vector_files(self):
        if time.time() - self.vscan > 4:
            self.vscan = time.time()
            try:
                sig = sorted((f, int(os.path.getmtime(os.path.join(self.map_dir, f)) // 30))
                             for f in os.listdir(self.map_dir) if f.endswith(".mtmap"))
            except OSError:
                sig = []
            if sig != self.vsig:
                if self.vsig is not None and len(sig) < len(self.vsig):
                    self.vmem.clear()  # a map was deleted
                self.vsig = sig
                self.vfiles = mapdata.map_files(self.map_dir)
                self.vmiss.clear()
        return self.vfiles

    def vec(self, z, x, y):
        """(surface, labels) of an offline-map tile; False while it's being drawn; None = not offline."""
        cover = [m for m in self.vector_files() if m.covers(z, x, y)]
        if not cover:
            return None
        if max(m.maxzoom for m in cover) + 3 < z and time.time() > self.offline_until:
            return None  # only a coarse overview here - the online map is sharper
        key = (z, x, y)
        hit = self.vmem.get(key)
        if hit:
            self.vmem.move_to_end(key)
            return hit
        t = self.vmiss.get(key)
        if t and time.time() - t < 45:
            return None
        if key not in self.vpending and len(self.vpending) < 24:
            if not self.workers:
                for _ in range(2):
                    threading.Thread(target=self._vworker, daemon=True).start()
                    self.workers += 1
            self.vpending.add(key)
            self.vreq.put(key)
        return False

    def poll(self):
        got = False
        while not self.vdone.empty():
            key, res = self.vdone.get()
            self.vpending.discard(key)
            if res is None:
                self.vmiss[key] = time.time()
            else:
                surf = pygame.image.frombytes(res[0], (256, 256), "RGB").convert()
                self.vmem[key] = (surf, res[1])
                if len(self.vmem) > self.cap_v:
                    self.vmem.popitem(last=False)
            got = True
        return got

    def path(self, z, x, y):
        return os.path.join(TILE_DIR, str(z), str(x), f"{y}.png")

    def get(self, z, x, y):
        if SKIN == "minimal":
            return None                       # minimal look: no map pictures, nodes on a plain grid
        key = (z, x, y)
        s = self.mem.get(key)
        if s is not None:
            self.mem.move_to_end(key)
            return s
        p = self.path(z, x, y)
        if os.path.exists(p):
            try:
                s = pygame.image.load(p).convert()
                self.mem[key] = s
                if len(self.mem) > self.cap_m:
                    self.mem.popitem(last=False)
                return s
            except Exception:
                os.remove(p)
        if key not in self.pending and time.time() > self.offline_until and not core.offline_mode():
            self.pending.add(key)
            self.want.put(key)
        return None

    def _fetch(self, z, x, y):
        p = self.path(z, x, y)
        if os.path.exists(p):
            return True
        url = TILE_URL.format(z=z, x=x, y=y)
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=8) as r:
            data = r.read()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p + ".tmp", "wb") as f:
            f.write(data)
        os.replace(p + ".tmp", p)
        return True

    def _worker(self):
        while True:
            key = self.want.get()
            try:
                self._fetch(*key)
                self.done.put(key)
                self.stats["ok"] += 1
            except Exception as ex:
                self.stats["fail"] += 1
                if self.stats["fail"] <= 3 or self.stats["fail"] % 50 == 0:
                    dlog("tiles: fetch failed #%d (%s: %s) - pausing downloads for 60 s" % (
                        self.stats["fail"], type(ex).__name__, str(ex)[:80]))
                self.offline_until = time.time() + 60
            finally:
                self.pending.discard(key)

    def save_area(self, lat1, lon1, lat2, lon2, z0, max_tiles=400):
        """Download the visible area (a few zoom levels deeper) for offline use, gently."""
        if self.saving:
            return 0
        keys = []
        for z in range(z0, min(z0 + 3, 17) + 1):
            x1, y1 = tile_xy(lat1, lon1, z)
            x2, y2 = tile_xy(lat2, lon2, z)
            for x in range(int(min(x1, x2)), int(max(x1, x2)) + 1):
                for y in range(int(min(y1, y2)), int(max(y1, y2)) + 1):
                    if not os.path.exists(self.path(z, x, y)):
                        keys.append((z, x, y))
        keys = keys[:max_tiles]
        if not keys:
            return 0
        self.saving = [0, len(keys)]

        def run():
            for k in keys:
                try:
                    self._fetch(*k)
                except Exception:
                    time.sleep(2)
                self.saving[0] += 1
                time.sleep(0.25)  # be polite to the tile server
            self.saving = None
        threading.Thread(target=run, daemon=True).start()
        return len(keys)


# ------------------------------------------------------------------ offline map downloads ---
def now_tick(obj, every):
    """True at most once per `every` seconds (per object)."""
    t = time.time()
    if t - getattr(obj, "_tick_t", 0) >= every:
        obj._tick_t = t
        return True
    return False


from mapdl import MapDownloads  # noqa: E402  (the map download queue; shared with Classic)


# ------------------------------------------------------------------ app ---
class Dash:
    @staticmethod
    def render_height():
        """Setting perf_res: native, 720 or 540 (picture height drawn; the GPU stretches it to the monitor)."""
        v = str(core.CFG.get("perf_res", "native")).strip().lower()
        return int(v) if v in ("720", "540") else 0

    def __init__(self):
        pygame.display.init()
        pygame.font.init()
        info = pygame.display.Info()
        want = self.render_height()          # 0 = the screen's own size; else draw at this height and let the GPU stretch it
        if os.environ.get("SDL_VIDEODRIVER") == "dummy":
            self.H = want or 1080
            self.W = round(self.H * 16 / 9)
            self.scr = pygame.display.set_mode((self.W, self.H))
        else:
            self.scr = None
            nw, nh = (info.current_w, info.current_h) if info.current_w > 0 else (0, 0)
            if want and nh > want * 1.05:
                try:
                    self.scr = pygame.display.set_mode((round(want * nw / nh), want), pygame.FULLSCREEN | pygame.SCALED)
                except Exception as ex:
                    print("lower-resolution drawing unavailable:", ex, file=sys.stderr)
                    self.scr = None
            if self.scr is None:
                self.scr = pygame.display.set_mode((0, 0), pygame.FULLSCREEN)
            self.W, self.H = self.scr.get_size()
        pygame.display.set_caption("MeshHop")
        pygame.mouse.set_visible(True)
        pygame.key.set_repeat()          # no pygame key repeat: it floods letters when a frame is slow (see key_tick)
        self._text_budget, self._held, self._loop_t = 0, None, time.monotonic()
        self._down = set()                  # keys physically down (a repeat of one already down is not a new press)
        pygame.key.start_text_input()
        self.s = self.H / 1080
        S = lambda v: max(1, int(v * self.s))  # noqa: E731
        self.S = S
        self.f = {
            "tiny": Font(SANS, S(15)), "small": Font(SANS, S(19)), "body": Font(SANS, S(23)),
            "bodyb": Font(BOLD, S(23)), "head": Font(BOLD, S(16)), "title": Font(BOLD, S(30)),
            "big": Font(BOLD, S(46)), "huge": Font(BOLD, S(132)), "mono": Font(MONO, S(19)),
        }
        self.e = Engine()
        self.e.screen_feed = self    # web access shows this screen in the browser
        self.sound = Sound()
        self.e.chime = self.sound.play
        self.e.chime_preview = self.sound.preview
        if os.environ.get("SDL_VIDEODRIVER") != "dummy":
            threading.Thread(target=self.sound.start, daemon=True).start()
        self.tiles = TileStore()
        self.screen = CFG.get("dash_start", "home") if CFG.get("dash_start", "home") in SCREENS else "home"
        if str(CFG.get("outpost", "off")).lower() == "on":
            self.screen = "outpost"
        self.buf, self.cur = "", 0
        self.chat_scroll = 0
        self.list_scroll = 0
        self.nodes_scroll = 0
        self.nodes_sort = ("heard", True)
        self.node_q = ""          # Nodes screen search text
        self.node_filter = "all"  # all / fav / companion / repeater / room / sensor
        self.sheet = None       # settings form / node details / add contact / my card / offline maps
        self.downloads = MapDownloads(os.path.join(DATA_DIR, "maps"))
        core_e = getattr(self, "e", None)
        if core_e is not None:
            core_e.pre_update = self.downloads.stop_for_update
        self.pick_loc = False   # map is waiting for a click to set this node's location
        self.hits = []          # (rect, action) for mouse clicks
        self.modal = None       # ("confirm", text, action) | ("help",)
        self.toast = None       # (text, color, until)
        self.op_sort, self.op_desc, self.op_focus = "ts", True, None      # Outpost: node sort + the node/relay being followed
        self.theme = None
        self.panel_cache = {}
        self.apply_theme()
        self.trunc, self.wraps = {}, {}
        self.contacts = {}
        self.map_z = None
        self.map_c = None       # (tile_x, tile_y) at map_z
        self.drag = None
        self.last_draw = 0
        self.last_input = time.time()
        self.asleep = False
        self._last_key, self._last_key_t = None, 0
        self.running = True
        self.tour = os.environ.get("MESHDASH_TOUR")
        try:
            import platform
            model = open("/proc/device-tree/model", "rb").read().strip(b"\0").decode(errors="replace")
        except OSError:
            model = platform.machine()
        dlog("start: v%s %s | screen %dx%d scale %.2f | python %s pygame %s | theme=%s skin=%s layout=%s | perf lowmem=%s" % (
            core.VERSION, model, self.W, self.H, self.s, sys.version.split()[0], pygame.version.ver,
            CFG.get("theme", "normal"), CFG.get("skin", "classic"), CFG.get("layout", "(default)"),
            self.pcfg("perf_lowmem")))
        self._fr = [0, 0.0, 0.0]                       # frames drawn, total ms, slowest ms since the last health line
        self._health_t = time.monotonic()
        self._health_cpu = (time.process_time(), time.monotonic())
        self._health_rxtx = (0, 0)

    # -------------------------------------------------- themes
    def apply_theme(self):
        """Use the theme in the settings (Normal / Dark / Night); cheap to call every frame."""
        name = CFG.get("theme", "normal").strip().lower()
        name = name if name in THEME_NAMES else "normal"
        skin = CFG.get("skin", "classic").strip().lower()
        skin = skin if skin in SKINS else "classic"
        if name == self.theme and skin == getattr(self, "_skin", None):
            return
        global SKIN
        self.theme = name
        self._skin = SKIN = skin
        set_theme_colors(name)
        self.panel_cache.clear()
        self._pc_bytes = 0
        self.__dict__.pop("_sg", None)
        self.bg = self.make_bg()
        self.e.dirty = True

    def next_skin(self):
        names = list(SKINS)
        cur = CFG.get("skin", "classic").strip().lower()
        new = names[(names.index(cur) + 1) % len(names)] if cur in names else "glass"
        core.save_override({"skin": new})
        self.apply_theme()
        self.e.set_status(f"Look: {SKINS[new]}")

    def next_theme(self):
        names = list(THEME_NAMES)
        new = names[(names.index(self.theme) + 1) % len(names)]
        core.save_override({"theme": new})
        self.apply_theme()
        self.e.set_status(f"Theme: {THEME_NAMES[new]}")

    def night_filter(self, area=None):
        """Night theme: the finished frame (or one area of it) in dim red only - easy on dark-adapted eyes."""
        g = pygame.transform.grayscale(self.scr.subsurface(area) if area else self.scr)
        g.fill((235, 34, 22), special_flags=pygame.BLEND_RGB_MULT)
        self.scr.blit(g, area.topleft if area else (0, 0))

    # -------------------------------------------------- drawing primitives
    def blob(self, w, color, alpha):
        """A soft round glow (for the glass background), drawn small and scaled up."""
        n = 64
        t = pygame.Surface((n, n), pygame.SRCALPHA)
        for i in range(n // 2, 0, -1):
            a = int(alpha * (1 - i / (n / 2)) ** 1.6)
            pygame.draw.circle(t, (*color[:3], a), (n // 2, n // 2), i)
        return pygame.transform.smoothscale(t, (w, w))

    def make_bg(self):
        if SKIN == "minimal":
            bg = pygame.Surface((self.W, self.H))
            bg.fill(BG_TOP)
            return bg.convert() if pygame.display.get_surface() else bg
        if SKIN == "glass":
            bg = pygame.Surface((self.W, self.H))
            for y in range(self.H):
                t = y / self.H
                pygame.draw.line(bg, _mix(BG_TOP, BG_BOT, t), (0, y), (self.W, y))
            light = _lum(BG_TOP) > 0.4
            a = 90 if light else 85
            big = int(self.H * 1.15)
            for col, (cx, cy, k) in ((CYAN, (0.12, 0.15, 1.0)), (MAGENTA, (0.92, 0.85, 1.05)), (PURPLE, (0.78, 0.05, 0.8))):
                w = int(big * k)
                bg.blit(self.blob(w, col, a), (int(self.W * cx - w / 2), int(self.H * cy - w / 2)))
            return bg.convert() if pygame.display.get_surface() else bg
        bg = pygame.Surface((self.W, self.H))
        for y in range(self.H):
            t = y / self.H
            c = [int(BG_TOP[i] + (BG_BOT[i] - BG_TOP[i]) * t) for i in range(3)]
            pygame.draw.line(bg, c, (0, y), (self.W, y))
        grid = pygame.Surface((self.W, self.H), pygame.SRCALPHA)
        step = self.S(48)
        for x in range(0, self.W, step):
            pygame.draw.line(grid, GRID, (x, 0), (x, self.H))
        for y in range(0, self.H, step):
            pygame.draw.line(grid, GRID, (0, y), (self.W, y))
        bg.blit(grid, (0, 0))
        return bg.convert() if pygame.display.get_surface() else bg

    PANEL_CACHE_MB = 48

    def cache_put(self, key, surf):
        """Panels and buttons are drawn once and reused, but big panels add up fast: cap the cache by size."""
        size = surf.get_width() * surf.get_height() * surf.get_bytesize()
        self._pc_bytes = getattr(self, "_pc_bytes", 0) + size
        if self._pc_bytes > self.PANEL_CACHE_MB << 20 or len(self.panel_cache) > (150 if self.PANEL_CACHE_MB < 48 else 400):
            self.panel_cache.clear()
            self._pc_bytes = size
        self.panel_cache[key] = surf

    def panel(self, rect, accent=None, hi=False, radius=None):
        self.pump()
        accent = accent or PURPLE
        r = pygame.Rect(rect)
        if SKIN == "minimal":
            pygame.draw.rect(self.scr, _mix(PANEL[:3], PANEL_HI[:3], 0.5 if hi else 0.0), r, border_radius=self.S(8))
            pygame.draw.rect(self.scr, _mix(PANEL[:3], TEXT, 0.18), r, 1, border_radius=self.S(8))
            return r
        radius = radius if radius is not None else self.S(18 if SKIN == "classic" else 28)
        if hi:                                     # popups: an opaque base so nothing behind shows through the text
            self.solid_under(r, radius)
        key = (r.w, r.h, accent, hi, radius, PANEL, SKIN)
        surf = self.panel_cache.get(key)
        if surf is None and SKIN == "glass":
            light = _lum(BG_TOP) > 0.4
            surf = self.rrect(r.w, r.h, radius, [
                ((255, 255, 255, 215 if light else 22) if not hi else (255, 255, 255, 235 if light else 36), 0, None),
                ((255, 255, 255, 235 if light else 58), 1, None),
                ((0, 0, 0, 26), 0, (radius, r.h - 2, r.w - 2 * radius, 2)) if light else ((255, 255, 255, 0), 0, (0, 0, 0, 0))])
            self.cache_put(key, surf)
        elif surf is None:
            surf = self.rrect(r.w, r.h, radius, [
                (PANEL_HI if hi else PANEL, 0, None), ((*accent, 70), max(2, self.S(3)), None),
                ((*accent, 200), 1, None), ((*accent, 230), 0, (radius, 0, min(self.S(70), r.w - 2 * radius), self.S(3)))])
            self.cache_put(key, surf)
        self.scr.blit(surf, r.topleft)
        return r

    def rrect(self, w, h, radius, layers, k=2):
        """Rounded-rectangle layers drawn at k× size and shrunk: smooth (anti-aliased) edges.
        layers: (rgba, border width or 0 for filled, None or a plain (x, y, w, h) rect)"""
        cr = int(radius) + 2
        if w * h > 90000 and w > 2 * cr + 8 and h > 2 * cr + 8:
            return self._rrect_fast(w, h, radius, layers, k, cr)
        big = pygame.Surface((w * k, h * k), pygame.SRCALPHA)
        for col, width, rect in layers:
            tmp = pygame.Surface((w * k, h * k), pygame.SRCALPHA)
            if rect:
                pygame.draw.rect(tmp, col, [int(v * k) for v in rect])
            else:
                pygame.draw.rect(tmp, col, (0, 0, w * k, h * k), width=int(width * k), border_radius=int(radius * k))
            big.blit(tmp, (0, 0))
        return pygame.transform.smoothscale(big, (w, h))

    def _rrect_fast(self, w, h, radius, layers, k, cr):
        """Same picture as rrect, but a big panel is built from one small smooth corner, stretched edges and a fill
        (a full-size supersampled panel costs ~70 ms on a Pi, which showed as a lag the first time a tab opened)."""
        sw = 2 * cr + 4
        small = self.rrect(sw, sw, radius, [(c, wd, None) for c, wd, rc in layers if rc is None], k)
        out = pygame.Surface((w, h), pygame.SRCALPHA)
        out.fill(small.get_at((sw // 2, sw // 2)), (cr, cr, w - 2 * cr, h - 2 * cr))
        out.blit(small, (0, 0), (0, 0, cr, cr))
        out.blit(small, (w - cr, 0), (sw - cr, 0, cr, cr))
        out.blit(small, (0, h - cr), (0, sw - cr, cr, cr))
        out.blit(small, (w - cr, h - cr), (sw - cr, sw - cr, cr, cr))
        sc = pygame.transform.scale
        out.blit(sc(small.subsurface((cr + 1, 0, 1, cr)), (w - 2 * cr, cr)), (cr, 0))
        out.blit(sc(small.subsurface((cr + 1, sw - cr, 1, cr)), (w - 2 * cr, cr)), (cr, h - cr))
        out.blit(sc(small.subsurface((0, cr + 1, cr, 1)), (cr, h - 2 * cr)), (0, cr))
        out.blit(sc(small.subsurface((sw - cr, cr + 1, cr, 1)), (cr, h - 2 * cr)), (w - cr, cr))
        for col, width, rect in layers:
            if rect and rect[2] > 0 and rect[3] > 0:
                bar = pygame.Surface((int(rect[2]), int(rect[3])), pygame.SRCALPHA)
                bar.fill(col)
                out.blit(bar, (int(rect[0]), int(rect[1])))
        return out

    def dot(self, color, center, r, width=0):
        """Anti-aliased circle (filled, or a ring when width > 0)."""
        x, y, r = int(center[0]), int(center[1]), max(1, int(r))
        if not (-30000 < x < 30000 and -30000 < y < 30000):      # far off the screen (zoomed in on the map): the
            return                                                # drawing library can't take it and would crash
        if width:
            for i in range(width):
                pygame.gfxdraw.aacircle(self.scr, x, y, r - i, color)
        else:
            pygame.gfxdraw.filled_circle(self.scr, x, y, r, color)
            pygame.gfxdraw.aacircle(self.scr, x, y, r, color)

    def text(self, s, pos, font="body", color=None, anchor="topleft", maxw=None):
        self.pump()
        color = color or TEXT
        f = self.f[font]
        s = str(s)
        if maxw:
            key = (s, font, int(maxw))
            t = self.trunc.get(key)
            if t is None:
                t = s
                if f.width(s) > maxw:
                    lo, hi = 0, len(s)
                    while lo < hi:  # binary search for the longest prefix that fits
                        mid = (lo + hi + 1) // 2
                        if f.main.size(s[:mid] + "…")[0] <= maxw:
                            lo = mid
                        else:
                            hi = mid - 1
                    t = s[:lo] + "…"
                if len(self.trunc) > 4000:
                    self.trunc.clear()
                self.trunc[key] = t
            s = t
        surf = f.render(s, color)
        r = surf.get_rect(**{anchor: pos})
        self.scr.blit(surf, r)
        return r

    def tile_head(self, r, title, accent, right=None):
        modern = SKIN == "glass"
        label, hf = (title, "bodyb") if modern else (title.upper(), "head")
        self.text(label, (r.x + self.S(22), r.y + self.S(14 if modern else 16)), hf, accent)
        if right:
            # in a narrow tile the note must not run into the title: use the shortest part that fits, or none
            room = r.w - self.S(20) - self.S(18) - self.S(16) - self.f[hf].width(label)
            parts = [right] + [q.strip() for q in right.split("·")[::-1] if q.strip() and q.strip() != right]
            for q in parts:
                if self.f["tiny"].width(q) <= room:
                    self.text(q, (r.right - self.S(18), r.y + self.S(16)), "tiny", DIM, "topright")
                    break

    def bar(self, rect, frac, color, bg=None):
        bg = bg or tuple(TEXT[:3]) + (30,)
        r = pygame.Rect(rect)
        s = pygame.Surface((r.w, r.h), pygame.SRCALPHA)
        pygame.draw.rect(s, bg, (0, 0, r.w, r.h), border_radius=r.h // 2)
        w = int(r.w * max(0.0, min(1.0, frac)))
        if w > 0:
            pygame.draw.rect(s, (*color, 255), (0, 0, max(w, r.h), r.h), border_radius=r.h // 2)
        self.scr.blit(s, r.topleft)

    def pill(self, text, pos, color, font="tiny", anchor="topleft"):
        f = self.f[font]
        dot = text.startswith("\u25cf ")                      # a status dot: drawn as a circle so it sits dead centre
        if dot:
            text = text[2:]
        t = f.render(text, color)
        pad = self.S(12)
        dotw = self.S(18) if dot else 0
        r = pygame.Rect(0, 0, t.get_width() + 2 * pad + dotw, t.get_height() + self.S(8))
        setattr(r, anchor, pos)
        if SKIN == "minimal":
            pygame.draw.rect(self.scr, _mix(PANEL[:3], color, 0.22), r, border_radius=r.h // 2)
        else:
            s = pygame.Surface(r.size, pygame.SRCALPHA)
            pygame.draw.rect(s, (*color, 40 if SKIN == "classic" else 56), (0, 0, *r.size), border_radius=r.h // 2)
            if SKIN == "classic":
                pygame.draw.rect(s, (*color, 160), (0, 0, *r.size), width=1, border_radius=r.h // 2)
            self.scr.blit(s, r.topleft)
        if dot:
            rad = max(3, self.S(5))
            pygame.draw.circle(self.scr, color, (r.x + pad + rad, r.centery), rad)
        self.scr.blit(t, (r.x + pad + dotw, r.y + self.S(4)))
        return r

    def button(self, rect, label, action, color=None, enabled=True, solid=False):
        self.pump()
        color = color or CYAN
        r = pygame.Rect(rect)
        hover = r.collidepoint(self.mouse_pos()) and enabled
        if SKIN == "minimal":
            pygame.draw.rect(self.scr, _mix(PANEL[:3], color, 0.32 if hover else 0.16), r, border_radius=self.S(8))
            pygame.draw.rect(self.scr, _mix(PANEL[:3], color, 0.7 if enabled else 0.25), r, 1, border_radius=self.S(8))
            s = None
        else:
            key = ("btn", r.w, r.h, color, hover, enabled, solid, SKIN)
            s = self.panel_cache.get(key)
        if s is None and SKIN != "minimal":
            layers = [(BACKING, 0, None)] if solid else []  # dark backing: readable over the map
            if SKIN == "glass":
                layers += [((*color, 80 if hover else 42), 0, None), ((255, 255, 255, 70 if enabled else 30), 1, None)]
                s = self.rrect(r.w, r.h, r.h // 2, layers)
            else:
                layers += [((*color, 70 if hover else 35), 0, None), ((*color, 220 if enabled else 80), max(1, self.S(2)), None)]
                s = self.rrect(r.w, r.h, self.S(12), layers)
            self.cache_put(key, s)
        if s is not None:
            self.scr.blit(s, r.topleft)
        room = r.w - self.S(24)
        font = next((f for f in ("bodyb", "body", "small") if self.f[f].width(label) <= room), "small")
        self.text(label, r.center, font, color if enabled else FAINT, "center", maxw=room)
        if enabled:
            self.hits.append((r, action))
        return r

    def icon(self, name, c, color, size):
        """A line icon, drawn four times larger and scaled down once (cached) so the edges are smooth."""
        size = int(size)
        key = (name, tuple(color[:3]), size)
        cache = self.__dict__.setdefault("_icons", {})
        surf = cache.get(key)
        if surf is None:
            q = 4
            pad = int(size * 0.3)
            big = pygame.Surface(((size + 2 * pad) * q, (size + 2 * pad) * q), pygame.SRCALPHA)
            big.fill((*color[:3], 0))                       # transparent pixels carry the colour: no dark fringe
            self._icon_draw(big, name, ((size / 2 + pad) * q, (size / 2 + pad) * q), color[:3], size * q)
            surf = pygame.transform.smoothscale(big, (size + 2 * pad, size + 2 * pad))
            if len(cache) > 64:
                cache.clear()
            cache[key] = surf
        self.scr.blit(surf, surf.get_rect(center=(int(c[0]), int(c[1]))))

    def _icon_draw(self, surf, name, c, color, size):
        x, y = c
        k = size / 2
        w = max(2, int(size / 10))
        if name == "home":
            pygame.draw.polygon(surf, color, [(x - k, y), (x, y - k), (x + k, y)], w)
            pygame.draw.rect(surf, color, (x - k * 0.7, y, k * 1.4, k * 0.8), w)
        elif name == "chat":
            pygame.draw.rect(surf, color, (x - k, y - k * 0.75, 2 * k, k * 1.3), w, border_radius=int(k / 3))
            pygame.draw.polygon(surf, color, [(x - k * 0.4, y + k * 0.5), (x - k * 0.7, y + k), (x, y + k * 0.55)])
        elif name == "nodes":
            pts = [(x, y - k * 0.7), (x - k * 0.8, y + k * 0.6), (x + k * 0.8, y + k * 0.6)]
            pygame.draw.lines(surf, color, True, pts, w)
            for p in pts:
                pygame.draw.circle(surf, color, p, k * 0.28)
        elif name == "map":
            pygame.draw.circle(surf, color, (x, y - k * 0.25), k * 0.55, w)
            pygame.draw.polygon(surf, color, [(x - k * 0.45, y), (x + k * 0.45, y), (x, y + k)])
        elif name == "radio":
            pygame.draw.line(surf, color, (x, y - k * 0.2), (x, y + k), w)
            for i in (1, 2):
                rr = pygame.Rect(0, 0, k * 0.8 * i, k * 0.8 * i)
                rr.center = (x, y - k * 0.2)
                pygame.draw.arc(surf, color, rr, -0.9, 0.9, w)
                pygame.draw.arc(surf, color, rr, math.pi - 0.9, math.pi + 0.9, w)
        elif name == "outpost":
            pygame.draw.circle(surf, color, (x, y + k * 0.35), k * 0.18)
            for rr in (0.55, 1.0):
                pygame.draw.arc(surf, color, (x - k * rr, y + k * 0.35 - k * rr, 2 * k * rr, 2 * k * rr),
                                math.pi * 0.2, math.pi * 0.8, w)
        elif name == "system":
            pygame.draw.rect(surf, color, (x - k, y - k * 0.8, 2 * k, k * 1.35), w, border_radius=int(k / 5))
            pygame.draw.line(surf, color, (x, y + k * 0.55), (x, y + k * 0.9), w)
            pygame.draw.line(surf, color, (x - k * 0.5, y + k * 0.95), (x + k * 0.5, y + k * 0.95), w)
        elif name == "flasher":
            pygame.draw.polygon(surf, color, [(x + k * 0.25, y - k), (x - k * 0.55, y + k * 0.15), (x - k * 0.05, y + k * 0.15),
                                              (x - k * 0.25, y + k), (x + k * 0.55, y - k * 0.2), (x + k * 0.05, y - k * 0.2)], w)
        elif name == "settings":
            pygame.draw.circle(surf, color, (x, y), k * 0.45, w)
            for i in range(8):
                a = i * math.pi / 4
                pygame.draw.line(surf, color, (x + math.cos(a) * k * 0.6, y + math.sin(a) * k * 0.6),
                                 (x + math.cos(a) * k, y + math.sin(a) * k), w + 1)

    # -------------------------------------------------- data helpers
    def contact_list(self):
        live = self.e.all_contacts()
        if live:
            self.contacts = {c.get("public_key", ""): c for c in live}
        return list(self.contacts.values())

    def stats(self):
        return self.e.stats or {}

    def located(self):
        return [c for c in self.contact_list() if (c.get("adv_lat") or c.get("adv_lon"))]

    def batt_mv(self):
        st = self.stats()
        if st.get("battery_mv"):
            return st["battery_mv"]
        b = self.e.batt
        try:
            return float(b.rstrip("V")) * 1000 if b.endswith("V") else None
        except ValueError:
            return None

    # -------------------------------------------------- frame
    def draw(self):
        self.hits = []
        self.toast_rect = None
        self.type_rects = []                   # text boxes on screen: a phone viewing remotely opens its keyboard there
        self.apply_theme()
        self.scr.blit(self.bg, (0, 0))
        self.draw_rail()
        self.draw_topbar()
        pf = getattr(self.e, "pending_find", None)
        if pf:
            self.e.pending_find = None
            self.sheet = {"kind": "find", "scroll": 0, "q": pf[0], "res": pf[1]}
        if self.screen != "outpost" and "_op" in self.e.__dict__:
            del self.e._op                                 # the Outpost cache is only kept while that tab is open
        getattr(self, "draw_" + self.screen)()
        self.draw_toast()
        offer = self.e.ident_offer
        if offer and id(offer) != getattr(self, "_offer_seen", None) and not self.sheet and not self.modal:
            self._offer_seen = id(offer)        # a new radio turned up: show the swap screen once
            self.screen = "radio"
            self.open_swap()
        self.maybe_show_updated()
        self.maybe_offer_fw()
        self.maybe_offer_update()
        if self.sheet:
            self.draw_sheet()
        if self.modal or self.e.modal:
            self.draw_modal()
        if self.theme == "night" and self.screen == "map":
            self.night_filter(self.content_rect())       # map pictures are full colour: tint just the map
        self.draw_hud()
        self.draw_testing()
        t0 = time.perf_counter()
        pygame.display.flip()
        self.perf("flip", t0)

    TESTING_FLAG = "/dev/shm/meshhop-testing"

    def testing_on(self):
        """True while this screen is being driven remotely for a test: the flag file was touched in the last 20 s."""
        try:
            return time.time() - os.stat(self.TESTING_FLAG).st_mtime < 20
        except OSError:
            return False

    def draw_testing(self):
        """Glowing red frame round the whole screen plus a label drifting round it, so nobody touches the Pi mid-test."""
        if not self.testing_on():
            return
        S, W, H, t = self.S, self.W, self.H, time.time()
        pulse = 0.55 + 0.45 * math.sin(t * 3.0)
        for i in range(S(14)):                                   # glow: strong at the edge, fading inward
            a = int(230 * pulse * (1 - i / S(14)) ** 1.6) + 20
            col = (255, 40, 40)
            ov = pygame.Surface((W - 2 * i, H - 2 * i), pygame.SRCALPHA)
            pygame.draw.rect(ov, col + (max(0, min(255, a)),), ov.get_rect(), 1)
            self.scr.blit(ov, (i, i))
        label = "TESTING IN PROGRESS  -  please don't touch"
        f = self.f["small"]
        w, h = f.width(label) + S(36), f.px + S(22)
        per = 2 * (W - w - S(30)) + 2 * (H - h - S(30))          # drift around the inside of the frame
        p = (t * S(70)) % per
        x0, y0, wx, hy = S(15), S(15), W - w - S(30), H - h - S(30)
        if p < wx:
            x, y = x0 + p, y0
        elif p < wx + hy:
            x, y = x0 + wx, y0 + p - wx
        elif p < 2 * wx + hy:
            x, y = x0 + wx - (p - wx - hy), y0 + hy
        else:
            x, y = x0, y0 + hy - (p - 2 * wx - hy)
        r = pygame.Rect(int(x), int(y), w, h)
        pygame.draw.rect(self.scr, (120, 0, 0), r, border_radius=S(10))
        pygame.draw.rect(self.scr, (255, 70, 70), r, max(2, S(3)), border_radius=S(10))
        self.text(label, r.center, "small", (255, 235, 235), "center")

    def clock_only_ok(self):
        """Between full redraws only the clock tile needs to change (its seconds)."""
        r = getattr(self, "clock_rect", None)
        tr = getattr(self, "toast_rect", None)
        return bool(self.screen == "home" and r and self.pcfg("perf_relaxed") != "on" and not self.testing_on()
                    and not (self.sheet or self.modal or self.e.modal or self.drag)
                    and getattr(self, "viewers", 0) == 0 and not (tr and tr.colliderect(r))
                    and time.time() - getattr(self, "view_t", 0) >= 3)

    def idle_interval(self, now):
        """How often a quiet screen redraws by itself. Everything that changes (messages, taps, map tiles, hover)
        already triggers its own redraw, so this only keeps clocks, ages and the blinking cursor fresh."""
        relaxed = self.pcfg("perf_relaxed") == "on"
        e = self.e
        if self.testing_on():
            return 0.1                                   # animate the test-in-progress frame
        busy = (self.sheet or self.modal or e.modal or self.drag or getattr(self, "node_focus", False)
                or self.screen in ("chat", "home")
                or (e.last_in and now - e.last_in[2] < 5.5) or now - e.last_status_t < 6.5
                or (getattr(e, "note", None) and now < e.note[2])
                or getattr(self, "viewers", 0) > 0 or now - getattr(self, "view_t", 0) < 3)
        if busy:
            if self.clock_only_ok():
                return 3.0                               # the clock tile redraws by itself each second (see run)
            if (self.screen == "home" and not relaxed and not (self.sheet or self.modal or e.modal)
                    and getattr(self, "viewers", 0) == 0):
                return 1.003 - self.last_draw % 1.0      # the clock shows seconds: redraw right as each one changes
            return 1.0 if relaxed else 0.5
        return 4.0 if relaxed else 2.0

    def rail_names(self):
        """Tabs on the left rail: Chat is hidden in outpost mode (nothing to send)."""
        if self.e.outpost():
            return [n for n in SCREENS if n not in ("chat", "settings")]
        return [n for n in SCREENS if n not in ("outpost", "settings")] if CFG.get("outpost_tab", "on") == "off" \
            else [n for n in SCREENS if n != "settings"]            # Settings opens from the System page (F8 still works)

    def content_rect(self):
        x = self.S(112)
        y = self.S(86)
        return pygame.Rect(x, y, self.W - x - self.S(20), self.H - y - self.S(20))

    def draw_rail(self):
        w = self.S(92)
        if SKIN == "glass":
            key = ("rail", w, self.H, PANEL, SKIN)
            g = self.panel_cache.get(key)
            if g is None:
                light = _lum(BG_TOP) > 0.4
                g = self.rrect(w - self.S(8), self.H - self.S(16), self.S(30), [
                    ((255, 255, 255, 215 if light else 24), 0, None), ((255, 255, 255, 235 if light else 58), 1, None)])
                self.cache_put(key, g)
            self.scr.blit(g, (self.S(4), self.S(8)))
        elif SKIN == "minimal":
            pygame.draw.rect(self.scr, PANEL[:3], (0, 0, w, self.H))
            pygame.draw.line(self.scr, _mix(PANEL[:3], TEXT, 0.18), (w - 1, 0), (w - 1, self.H))
        else:
            s = pygame.Surface((w, self.H), pygame.SRCALPHA)
            s.fill(SHADE)
            pygame.draw.line(s, (*PURPLE, 120), (w - 1, 0), (w - 1, self.H), 1)
            self.scr.blit(s, (0, 0))
        self.text("MH", (w // 2, self.S(42)), "title", CYAN, "center")
        hx, hy, hr = w // 2, self.S(22), self.S(22)          # hop arc over the logo: three dots, like the app icon
        for i, (dx, dy, col) in enumerate(((-1, 0, GREEN), (0, -0.6, AMBER), (1, 0, CYAN))):
            pygame.draw.circle(self.scr, col, (int(hx + dx * hr * 0.8), int(hy + dy * hr * 0.6)), max(3, self.S(3)))
        y = self.S(110)
        unread = sum(c.unread for c in self.e.convs.values())
        mp = self.mouse_pos()
        names = self.rail_names()
        step = min(self.S(104), (self.H - y - self.S(10)) // max(1, len(names)))
        for i, name in enumerate(names):
            r = pygame.Rect(self.S(8), y, w - self.S(16), step - self.S(8))
            active = name == self.screen
            if active or r.collidepoint(mp):
                hl = pygame.Surface(r.size, pygame.SRCALPHA)
                if active and SKIN == "glass":
                    pygame.draw.rect(hl, (*CYAN, 70), (0, 0, *r.size), border_radius=self.S(24))
                elif active:
                    pygame.draw.rect(hl, (*CYAN, 46), (0, 0, *r.size), border_radius=self.S(16))
                    pygame.draw.rect(hl, (*CYAN, 130), (0, 0, *r.size), 2, border_radius=self.S(16))
                else:
                    pygame.draw.rect(hl, (*TEXT[:3], 16), (0, 0, *r.size), border_radius=self.S(16))
                self.scr.blit(hl, r.topleft)
            if active and SKIN != "glass":
                pygame.draw.rect(self.scr, CYAN, (0, r.y + self.S(24), self.S(5), r.h - self.S(48)), border_radius=self.S(3))
            col = CYAN if active else DIM
            self.icon(name, (r.centerx, r.y + int(r.h * 0.40)), col, int(self.S(36) * min(1.0, r.h / self.S(96))))
            self.text(f"{LABELS[name]}", (r.centerx, r.y + int(r.h * 0.75)), "small" if active and SKIN != "glass" else "tiny", col, "center")
            self.text(f"F{i + 1}", (r.right - self.S(8), r.y + self.S(6)), "tiny", FAINT, "topright")
            if name == "chat" and unread:
                self.dot(MAGENTA, (r.right - self.S(18), r.y + self.S(26)), self.S(14))
                self.text(str(min(unread, 99)), (r.right - self.S(18), r.y + self.S(26)), "tiny", (255, 255, 255), "center")
            self.hits.append((r, ("screen", name)))
            y += step

    def light_levels(self, now=None):
        """How bright the RX and TX lights are (0..1): full when a packet has just been heard or sent, fading out."""
        now = now or time.time()
        e = self.e
        rx = max(0.0, 1 - max(0.0, now - getattr(e, "rx_t", 0) - 0.08) / 0.35)
        tx = max(0.0, 1 - max(0.0, now - getattr(e, "tx_t", 0) - 0.25) / 0.7)
        if not e.connected:
            rx = tx = 0.0
        return round(rx * 6) / 6, round(tx * 6) / 6

    def draw_lights(self):
        r = self.lights_rect
        rx, tx = self.light_levels()
        self._lights_drawn = (rx, tx)
        S = self.S
        x = r.right
        for lab, k, col in (("RX", rx, GREEN), ("TX", tx, RED)):
            tw = self.f["tiny"].width(lab)
            x -= tw
            self.text(lab, (x, r.centery), "tiny", DIM if k < 0.2 else col, "midleft")
            x -= S(16)
            off = _mix(PANEL[:3], TEXT, 0.16)
            c = _mix(off, col, k)
            if k > 0.2 and SKIN != "minimal":
                g = pygame.Surface((S(40), S(40)), pygame.SRCALPHA)
                pygame.draw.circle(g, (*col, int(70 * k)), (S(20), S(20)), S(16))
                self.scr.blit(g, (x - S(20), r.centery - S(20)))
            self.dot(c, (x, r.centery), S(8))
            x -= S(30)

    def lights_tick(self, now):
        """Redraw just the lights when their brightness changes (a few milliseconds, never a full frame)."""
        r = getattr(self, "lights_rect", None)
        e = self.e
        if not r or self.sheet or self.modal or e.modal:
            return
        last = getattr(self, "_lights_drawn", (0.0, 0.0))
        if last == (0.0, 0.0) and now - max(getattr(e, "rx_t", 0), getattr(e, "tx_t", 0)) > 2:
            return
        if self.light_levels(now) == last:
            return
        hits, self.hits = self.hits, []
        self.scr.blit(self.bg, r, r)
        self.draw_lights()
        self.hits = hits
        try:
            pygame.display.update(r)
        except pygame.error:
            pygame.display.flip()

    def rail_frame(self):
        """Redraw only the left tab strip (hover highlight) between full frames: a few milliseconds, no waiting."""
        r = pygame.Rect(0, 0, self.S(92), self.H)
        hits, self.hits = self.hits, []
        self.scr.blit(self.bg, r, r)
        self.draw_rail()
        self.hits = hits
        try:
            pygame.display.update(r)
        except pygame.error:
            pygame.display.flip()

    def draw_topbar(self):
        e = self.e
        x = self.S(112)
        self.text("MeshHop", (x, self.S(22)), "title", TEXT)
        nx = x + self.f["title"].width("MeshHop") + self.S(18)
        self.text(e.node_name, (nx, self.S(30)), "body", DIM)
        px = nx + self.f["body"].width(e.node_name) + self.S(24)
        rc = getattr(e, "radio_cfg", {}) or {}
        if e.connected:
            r = self.pill(f"● LINKED  {rc.get('freq', 0) or 0:.3f} MHz", (px, self.S(28)), GREEN)
        else:
            r = self.pill("● NO RADIO", (px, self.S(28)), RED)
        px = r.right + self.S(10)
        trips = (e.pi or {}).get("usb_trips", 0)
        r = self.pill("USB OK" if not trips else f"USB {trips} TRIPS", (px, self.S(28)), GREEN if not trips else RED)
        px = r.right + self.S(10)
        pct = lipo_pct(self.batt_mv()) if self.e.battery_state()[0] is not False else None
        if pct is not None:
            r = self.pill(f"BATT {pct}%", (px, self.S(28)), GREEN if pct > 40 else (AMBER if pct > 15 else RED))
        if self.e.blaster():
            r = self.pill("RF BLASTER", (r.right + self.S(10), self.S(28)), RED)
            self.hits.append((r, ("blaster",)))
        if self.e.update.get("state") == "available":
            r = self.pill(f"UPDATE {self.e.update.get('latest')}", (r.right + self.S(10), self.S(28)), MAGENTA)
            self.hits.append((r, ("screen", "system")))
        if core.offline_mode():
            r = self.pill("⚠ OFFLINE MODE", (r.right + self.S(10), self.S(28)), AMBER)
            self.hits.append((r, ("offline",)))              # tap: back online
        elif e.pi:
            nt = getattr(e, "net", None) or {}
            dbm = e.pi.get("wifi_dbm")
            how = f"WI-FI {dbm} dBm" if dbm is not None else "ETHERNET"
            if not e.pi.get("ip"):
                lab, col = "NO NETWORK - tap for Wi-Fi", AMBER
            elif nt and time.time() - nt.get("t", 0) < 300 and not nt.get("ok"):
                lab, col = how + " - NO INTERNET", AMBER
            elif nt.get("ok"):
                lab, col = "● " + how, GREEN if dbm is None or dbm > -72 else AMBER
            else:
                lab, col = how, DIM
            r = self.pill(lab, (r.right + self.S(10), self.S(28)), col)
            self.hits.append((r, ("offline",) if e.pi.get("ip") else ("wifi",)))   # tap: offline mode on (no network: Wi-Fi setup)
        now = datetime.datetime.now()
        stamp = now.strftime("%a %b %d   ") + core.hm(now)
        self.text(stamp, (self.W - self.S(24), self.S(28)), "bodyb", TEXT, "topright")
        lx = self.W - self.S(24) - self.f["bodyb"].width(stamp) - self.S(22)
        self.lights_rect = pygame.Rect(lx - self.S(150), self.S(14), self.S(150), self.S(50))
        self.draw_lights()
        lx = self.lights_rect.left - self.S(8)
        if self.screen == "home":
            # look options, one tap each: they sit between the status pills and the date
            skin = CFG.get("skin", "classic").strip().lower()
            opts = (("Look: " + SKINS.get(skin, "Classic").split()[-1], ("skin",), MAGENTA),
                    ("Layout: " + LAYOUTS[self.layout_name()][0].split()[0], ("layout",), GREEN),
                    ("Theme: " + THEME_NAMES[self.theme].split()[0], ("theme",), PURPLE))
            x = lx
            # all three buttons always show; the full label (Layout: Quiet) when it fits, else just the value so
            # they never draw over the status pills (they did at 1080p)
            floor = r.right + self.S(16)
            tw = lambda t: self.f["tiny"].width(t) + self.S(32)
            keep = [o[0] for o in opts]
            keep = [t.split(": ", 1)[-1] for t in keep]      # always just the value (Dark / Current / Minimal), same at every size
            for (lab0, act, col), lab in zip(opts, keep):
                if not lab:
                    continue
                pr = self.pill(lab, (x, self.S(26)), col, "tiny", "topright")
                self.hits.append((pr.inflate(0, self.S(14)), act))
                x = pr.left - self.S(8)

    UPD_LATER = os.path.join(core.DATA_DIR, "update-later")

    def update_later_version(self):
        try:
            with open(self.UPD_LATER) as f:
                return f.read().strip()
        except OSError:
            return ""

    def maybe_offer_update(self):
        """A new version is ready: ask once - Update now or Later. Later keeps quiet until the next release.
        Never while he's typing, in a settings form or another question."""
        up = self.e.update
        v = up.get("latest")
        if up.get("state") != "available" or not v or self.modal or self.e.modal or self.sheet:
            return
        if v == getattr(self, "_upd_offered", None) or v == self.update_later_version():
            return
        if time.time() < getattr(self, "_upd_delay_until", 0):
            return
        if self.buf.strip() or self.screen == "nodes" and self.node_q:
            return
        self._upd_offered = v
        self.upd_deadline = time.time() + self.UPD_COUNTDOWN
        core.dlog(f"update: offering {v}, auto-update {'on' if self.auto_update_on() else 'off'}")
        self.modal = ("update", v, up.get("notes") or "")

    LAST_VER = os.path.join(core.DATA_DIR, "last-version")

    def maybe_show_updated(self):
        """After an update (and the restart that follows): tell him once that it worked."""
        if getattr(self, "_updated_checked", False) or self.modal or self.e.modal or self.sheet:
            return
        self._updated_checked = True
        cur = core.installed_version()
        try:
            with open(self.LAST_VER) as f:
                old = f.read().strip()
        except OSError:
            old = ""
        try:
            with open(self.LAST_VER, "w") as f:
                f.write(cur + "\n")
        except OSError as ex:
            core.dlog(f"update: couldn't save the running version: {ex!r}")
        if not old or old == cur:
            return                                   # first run, or nothing changed
        notes = ""
        try:
            for c in self.e.release_notes():
                if c.get("version") == cur:
                    notes = str(c.get("notes") or "")
                    break
        except Exception:
            pass
        core.dlog(f"update: now running {cur} (was {old}), showing the updated window")
        self.modal = ("updated", cur, old, notes)

    def maybe_offer_fw(self):
        e = self.e
        if getattr(e, "flashing", False) or getattr(e, "flash_done", False):
            if not self.modal or self.modal[0] != "flashing":
                self.modal, self.sheet = ("flashing",), None       # progress window: stays until he closes the result
            return
        if not getattr(e, "fw_alert", False) or self.modal or e.modal or self.sheet or self.buf.strip():
            return
        e.fw_alert = False
        self.modal = ("fw",)

    UPD_COUNTDOWN = 180            # seconds before an unanswered update popup installs itself
    UPD_DELAY = 30 * 60            # how long Delay waits before asking again

    def auto_update_on(self):
        return str(CFG.get("auto_update", "on")).strip().lower() != "off"

    def upd_tick(self, now):
        """Called every loop: keep the countdown moving and install when it runs out (if allowed)."""
        up = self.e.update
        if self.screen == "system" and up.get("state") in ("current", "available", "error") \
                and time.time() - up.get("checked", 0) > 45 and time.time() - getattr(self, "_upd_poll", 0) > 45:
            self._upd_poll = time.time()          # System page open: keep "latest is ..." fresh instead of waiting 10 minutes
            asyncio.create_task(self.e.check_update(quiet=True))
        if not (self.modal and self.modal[0] == "update"):
            return
        if now - self.last_draw >= 1:
            self.e.dirty = True
        if self.auto_update_on() and now >= getattr(self, "upd_deadline", now + 1):
            core.dlog("update: countdown finished, installing")
            self.act(("upd_now",))

    def msg_popup_on(self):
        """The bottom-right preview when a new message arrives (off unless turned on in Settings)."""
        return str(CFG.get("msg_popup", "off")).strip().lower() == "on"

    def draw_toast(self):
        e = self.e
        t = None
        nt = getattr(e, "note", None)
        if nt and time.time() < nt[2]:
            t = (nt[0], {"ok": GREEN, "err": RED, "wait": AMBER}.get(nt[1], CYAN))
        elif e.last_in and time.time() - e.last_in[2] < 5 and self.screen != "chat" and self.msg_popup_on():
            conv, m, _ = e.last_in
            t = (f"{conv.label}  {m['who'] or ''}: {m['text']}", MAGENTA)
        elif time.time() - e.last_status_t < 6 and e.status:
            t = (e.status, AMBER)
        if not t:
            return
        txt, col = t
        w = min(self.S(760), self.f["body"].width(txt) + self.S(48))
        r = pygame.Rect(self.W - w - self.S(24), self.H - self.S(84), w, self.S(60))
        self.toast_rect = r
        self.panel(r, col, hi=True, radius=self.S(14))
        self.text(txt, (r.x + self.S(24), r.centery), "body", TEXT, "midleft", maxw=w - self.S(48))

    # -------------------------------------------------- HOME
    def grid(self, cols=4, rows=3):
        c = self.content_rect()
        g = self.S(16)
        cw = (c.w - (cols - 1) * g) / cols
        rh = (c.h - (rows - 1) * g) / rows

        def cell(col, row, cs=1, rs=1):
            return pygame.Rect(int(c.x + col * (cw + g)), int(c.y + row * (rh + g)),
                               int(cw * cs + g * (cs - 1)), int(rh * rs + g * (rs - 1)))
        return cell

    def layout_name(self):
        n = CFG.get("layout", "").strip().lower()
        if n in LAYOUTS:
            return n
        return {"glass": "modern", "minimal": "quiet"}.get(SKIN, "current")      # each look has its own default

    def next_layout(self):
        names = list(LAYOUTS)
        new = names[(names.index(self.layout_name()) + 1) % len(names)]
        core.save_override({"layout": new})
        self.panel_cache.clear()
        self._pc_bytes = 0
        self.e.dirty = True
        self.e.set_status(f"Home layout: {LAYOUTS[new][0]}")

    def draw_home(self):
        _label, cols, rows, tiles = LAYOUTS[self.layout_name()]
        cell = self.grid(cols, rows)
        draw = dict(clock=self.home_clock, battery=self.home_battery, signal=self.home_signal,
                    messages=self.home_messages, nearby=self.home_nearby_tile, nodes=self.home_nodes,
                    radio=self.home_radio, traffic=self.home_traffic, system=self.home_system)
        for name, col, row, cs, rs in tiles:
            r = cell(col, row, cs, rs)
            if name == "clock":
                self.clock_rect = r
            draw[name](r)

    def home_clock_wall(self, r):
        """The clock in a tall or narrow tile: one big centred time, the date above it, sun times below."""
        S = self.S
        now = datetime.datetime.now()
        big = core.hm(now).split(" ")
        clk = self.f["huge"].render(big[0], TEXT)
        k = min((r.h * 0.55) / clk.get_height(), (r.w * 0.78) / clk.get_width())
        clk = pygame.transform.smoothscale(clk, (int(clk.get_width() * k), int(clk.get_height() * k)))
        t = clk.get_rect(center=(r.centerx, r.centery))
        self.scr.blit(clk, t)
        self.text(now.strftime("%A, %B %d %Y"), (r.centerx, t.y - S(18)), "bodyb", DIM, "midbottom", maxw=r.w - S(40))
        sub = now.strftime(":%S") + (("  " + big[1]) if len(big) > 1 else "")
        self.text(sub, (r.centerx, t.bottom + S(8)), "big", CYAN, "midtop")
        loc = self.e.self_loc
        if loc:
            sr, ss = sun_times(loc[0], loc[1], now.date())
            if sr and ss:
                line = f"Sunrise {core.hm(sr)}    Sunset {core.hm(ss)}"
                y = r.bottom - S(22)
                if y - S(22) > t.bottom + S(70):
                    self.text(line, (r.centerx, y), "small", DIM, "midbottom", maxw=r.w - S(30))

    def home_clock(self, r):
        self.panel(r, CYAN)
        if r.h > self.S(420) or r.w < self.S(700):
            return self.home_clock_wall(r)
        now = datetime.datetime.now()
        S = self.S
        big = core.hm(now).split(" ")
        rx = r.x + r.w * 0.62
        # the big clock, with AM/PM stacked above the seconds; shrinks to fit left of the info column
        x0 = r.x + S(28)
        side = max(self.f["big"].width(":00"), self.f["big"].width("PM") if len(big) > 1 else 0) + S(10)
        room = rx - S(24) - x0 - side
        clk = self.f["huge"].render(big[0], TEXT)
        full_h = clk.get_height()
        if clk.get_width() > room > 0:
            k = room / clk.get_width()
            clk = pygame.transform.smoothscale(clk, (int(clk.get_width() * k), int(clk.get_height() * k)))
        t = clk.get_rect(midleft=(x0, r.centery + S(6)))
        self.scr.blit(clk, t)
        drop = int(S(30) * t.h / max(1, full_h))
        self.text(now.strftime(":%S"), (t.right + S(6), t.bottom - drop), "big", CYAN, "bottomleft")
        if len(big) > 1:   # AM / PM
            self.text(big[1], (t.right + S(10), t.top + int(drop * 0.5)), "big", DIM, "topleft")
        self.text(now.strftime("%A, %B %d %Y"), (r.x + S(32), r.y + S(20)), "bodyb", DIM)
        loc = self.e.self_loc
        rows = []
        if loc:
            sr, ss = sun_times(loc[0], loc[1], now.date())
            if sr and ss:
                rows += [("SUNRISE", core.hm(sr), AMBER), ("SUNSET", core.hm(ss), MAGENTA),
                         ("DAYLIGHT", self.e.dur((ss - sr).total_seconds()), DIM)]
        pi = self.e.pi or {}
        rows.append(("PI UP", self.e.dur(pi.get("uptime", 0)), DIM))
        rows.append(("CLOCK", "NTP synced" if pi.get("ntp") else "not synced", GREEN if pi.get("ntp") else AMBER))
        y = r.y + S(28)
        for lab, val, col in rows[:5]:
            self.text(lab, (rx, y), "head", FAINT)
            self.text(val, (rx + S(130), y - S(3)), "bodyb", col)
            y += S(44)

    def home_battery(self, r):
        has, why = self.e.battery_state()
        if has is False:
            return self.home_usb_power(r, why)
        self.panel(r, GREEN)
        self.tile_head(r, "Battery", GREEN, "radio")
        mv = self.batt_mv()
        pct = lipo_pct(mv)
        S = self.S
        col = GREEN if (pct or 0) > 40 else (AMBER if (pct or 0) > 15 else RED)
        self.text(f"{pct}%" if pct is not None else "--", (r.x + S(20), r.y + S(50)), "big", col)
        self.bar((r.x + S(20), r.y + S(120), r.w - S(40), S(16)), (pct or 0) / 100, col)
        v = f"{mv / 1000:.2f} V" if mv else "-"
        self.text(v, (r.x + S(20), r.y + S(150)), "body", DIM)
        if self.e.radio_temp is not None:
            self.text(f"{self.e.radio_temp:.0f}°C radio", (r.right - S(20), r.y + S(150)), "body", DIM, "topright")
        pt, lv = self.e.pi_power(self.e.pi or {})
        self.text("Pi input  " + pt, (r.x + S(20), r.y + S(178)), "small", (GREEN, AMBER, RED)[lv], maxw=r.w - S(40))
        if r.h >= S(215):
            w, lv, wy = self.e.power_overall()
            self.text("Overall  " + w + (f"  ({wy})" if wy else ""), (r.x + S(20), r.y + S(202)), "bodyb", (GREEN, AMBER, RED)[lv],
                      maxw=r.w - S(40))
        self.hits.append((r, ("screen", "radio")))

    def home_usb_power(self, r, why):
        """Battery tile for a radio with no battery: show how it's powered instead."""
        S = self.S
        pi = self.e.pi or {}
        trips = pi.get("usb_trips", 0)
        col = GREEN if not trips else AMBER
        self.panel(r, CYAN)
        self.tile_head(r, "Power", CYAN, "no battery")
        self.text("USB", (r.x + S(20), r.y + S(50)), "big", CYAN)
        self.text("powered by the Pi", (r.x + S(150), r.y + S(78)), "body", DIM, maxw=r.w - S(170))
        self.bar((r.x + S(20), r.y + S(120), r.w - S(40), S(16)), 1.0 if not trips else 0.5, col)
        mv = self.batt_mv()
        self.text("Radio supply   " + (f"{mv / 1000:.2f} V" if mv else "-"), (r.x + S(20), r.y + S(146)), "body", TEXT,
                  maxw=r.w - S(40))
        pt, lv = self.e.pi_power(pi)
        if trips:
            pt, lv = f"USB dipped {trips}x", max(lv, 1)
        self.text("Pi input   " + pt, (r.x + S(20), r.y + S(172)), "body", (GREEN, AMBER, RED)[lv], maxw=r.w - S(40))
        w, lv, wy = self.e.power_overall()
        self.text("Overall  " + w + (f"  ({wy})" if wy else ""), (r.x + S(20), r.y + S(204)), "bodyb", (GREEN, AMBER, RED)[lv],
                  maxw=r.w - S(40))
        self.hits.append((r, ("screen", "radio")))

    def home_signal(self, r):
        st = self.stats()
        self.panel(r, MAGENTA)
        self.tile_head(r, "Signal", MAGENTA, "noise floor")
        S = self.S
        nf = st.get("noise_floor")
        col = (GREEN if nf is not None and nf <= -105 else AMBER if nf is not None and nf <= -95 else RED) if nf is not None else DIM
        nr = self.text(f"{nf} dBm" if nf is not None else "--", (r.x + S(20), r.y + S(50)), "big", col)
        word, wcol = self.signal_verdict(st)
        frac = 0 if nf is None else (min(-60, max(-130, nf)) + 130) / 70
        self.bar((r.x + S(20), r.y + S(120), r.w - S(40), S(16)), frac, col)
        if word:
            self.text(word, (r.x + S(20), r.y + S(146)), "bodyb", wcol, maxw=r.w - S(40))
        if st.get("last_rssi") is not None:
            self.text(f"last packet {st['last_rssi']} dBm  ·  SNR {st.get('last_snr', 0):+.1f}",
                      (r.x + S(20), r.y + S(180)), "small", DIM, maxw=r.w - S(40))
        g = pygame.Rect(r.x + S(20), r.y + S(214), r.w - S(40), r.bottom - S(30) - (r.y + S(214)))
        if g.h > S(50):
            self.signal_graph(g)
        self.hits.append((r, ("screen", "radio")))

    def signal_verdict(self, st):
        """A few plain words for the radio's surroundings: noise floor first, then how packets are arriving."""
        nf = st.get("noise_floor")
        if nf is None:
            return "", DIM
        hist = [h for h in self.e.signal_history() if h[3] is not None and time.time() - h[0] < 1800]
        snr = sum(h[3] for h in hist) / len(hist) if hist else None
        bad, good = st.get("recv_errors", 0) or 0, st.get("recv", 0) or 0
        err = 100 * bad / (bad + good) if bad + good > 50 else 0
        if nf > -90:
            return "Heavy noise - range reduced", RED
        if nf > -100:
            return "Noisy - some interference", AMBER
        if err > 15:
            return "Quiet, but many garbled packets", AMBER
        if snr is not None and snr < -5:
            return "Quiet - packets arriving weak", AMBER
        if nf <= -110:
            return "Excellent - very quiet", GREEN
        return "Good - normal background", GREEN

    def signal_graph(self, g):
        """The graph is redrawn only when its data or the 1-pixel scroll step changes: it has about a thousand points
        and costs 20+ ms to draw, but nothing about it moves between radio reports."""
        S = self.S
        hist = self.e.signal_history()
        now = time.time()
        span = max(600, min(3 * 3600, now - hist[0][0])) if hist else 600
        last = hist[-1][0] if hist else 0
        key = (g.size, len(hist), last, int((now - last) * g.w / span),         # scrolled one more pixel?
               int(math.log(span) * 2 * g.w),                                    # time span grown by half a pixel's worth?
               PANEL, MAGENTA, INK, self.W)
        area = pygame.Rect(g.x, g.y, g.w, g.h + S(26)).clip(self.scr.get_rect())
        hit = self.__dict__.get("_sg")
        if hit and hit[0] == key and hit[1] == area.topleft:
            self.scr.blit(hit[2], area.topleft)
            return
        self.signal_graph_draw(g)
        self._sg = (key, area.topleft, self.scr.subsurface(area).copy())

    def signal_graph_draw(self, g):
        """Noise floor over the last few hours (line) with the strength of packets heard (dots)."""
        S = self.S
        hist = list(self.e.signal_history())
        lo, hi = -125, -45
        marks = (-120, -100, -80, -60) if g.h >= S(110) else (-110, -70)
        lw = max(self.f["tiny"].width(str(m)) for m in marks) + S(8)   # dBm scale sits past the right end
        scale_x = g.right
        g = pygame.Rect(g.x, g.y, g.w - lw, g.h)
        pygame.draw.rect(self.scr, INK, g, border_radius=S(8))
        grid = [(dbm, g.bottom - (dbm - lo) / (hi - lo) * g.h) for dbm in marks]
        for dbm, y in grid:                                         # light grid lines + their values
            pygame.draw.line(self.scr, TILE_EDGE, (g.x, y), (g.right, y))
            self.text(str(dbm), (scale_x, y), "tiny", FAINT, "midright")
        if len(hist) < 2:
            self.text("graph fills in as the radio reports (every 10 s)", g.center, "tiny", FAINT, "center")
            return
        now = time.time()
        span = max(600, min(3 * 3600, now - hist[0][0]))
        X = lambda t: g.x + (1 - (now - t) / span) * g.w              # noqa: E731
        Y = lambda v: g.bottom - (min(hi, max(lo, v)) - lo) / (hi - lo) * g.h   # noqa: E731
        for t, nf, rssi, snr in hist:                               # packets: dot coloured by SNR
            if rssi is not None and now - t <= span:
                c = GREEN if (snr or 0) >= 5 else AMBER if (snr or 0) >= -5 else RED
                pygame.draw.circle(self.scr, c, (int(X(t)), int(Y(rssi))), max(1, S(2)))
        pts = [(X(t), Y(nf)) for t, nf, *_ in hist if now - t <= span and nf is not None]
        if len(pts) > 1:
            pygame.draw.aalines(self.scr, MAGENTA, False, pts)
            pygame.draw.lines(self.scr, MAGENTA, False, pts, max(1, S(2)))
        lab = f"{span / 3600:.0f}h ago" if span >= 3600 else f"{span / 60:.0f}m ago"
        key = [("noise", MAGENTA), ("clear", GREEN), ("weak", AMBER), ("barely", RED)]
        kw = sum(S(18) + self.f["tiny"].width(k) + S(12) for k, _ in key) - S(12)
        lr = self.text(lab, (g.x + S(4), g.bottom + S(2)), "tiny", FAINT)
        nr = self.text("now", (g.right, g.bottom + S(2)), "tiny", FAINT, "topright")
        x = (lr.right + nr.left) // 2 - kw // 2                     # centred between the two time labels
        if x < lr.right + S(10) or x + kw > nr.left - S(10):        # too tight: drop the words, keep the colours
            key = [("", c) for _, c in key]
            kw = len(key) * S(30)
            x = (lr.right + nr.left) // 2 - kw // 2
        for name, c in key:                                          # key: line + packet dot colours
            if c == MAGENTA:
                pygame.draw.line(self.scr, c, (x, g.bottom + S(11)), (x + S(14), g.bottom + S(11)), max(1, S(2)))
            else:
                pygame.draw.circle(self.scr, c, (x + S(6), g.bottom + S(11)), max(2, S(4)))
            x += S(18)
            if name:
                tr = self.text(name, (x, g.bottom + S(2)), "tiny", DIM)
                x = tr.right + S(12)
            else:
                x += S(12)

    def all_messages(self):
        msgs = []
        for c in self.e.convs.values():
            for m in self.e.shown(c)[-6:]:
                msgs.append((m["ts"], c, m))
        msgs.sort(key=lambda t: t[0], reverse=True)
        return msgs

    def home_messages(self, r):
        self.panel(r, BLUE)
        unread = sum(c.unread for c in self.e.convs.values())
        self.tile_head(r, "Messages", BLUE, f"{unread} unread" if unread else "all read")
        S = self.S
        y = r.y + S(50)
        rowh = S(40)
        for ts, c, m in self.all_messages():
            if y + rowh > r.bottom - S(8):
                break
            who = self.e.who_label(m, c)
            self.text(core.hm(ts, short=True), (r.x + S(20), y), "small", FAINT)
            self.text(c.label, (r.x + S(90), y), "small", CYAN, maxw=S(170))
            self.text(who, (r.x + S(270), y), "small", GREEN if m["dir"] == "out" else name_color(who), maxw=S(170))
            oc = self.scr.get_clip()      # emoji can measure narrower than they draw, so cut hard at the tile edge
            self.scr.set_clip(pygame.Rect(r.x + S(450), y - S(4), r.w - S(470), rowh))
            self.text(m["text"], (r.x + S(450), y), "small", TEXT, maxw=r.w - S(470))
            self.scr.set_clip(oc)
            row = pygame.Rect(r.x + S(10), y - S(4), r.w - S(20), rowh)
            self.hits.append((row, ("open", c.key)))
            y += rowh
        if not self.e.convs:
            self.text("Waiting for messages…", (r.x + S(20), y), "body", DIM)

    def home_nodes(self, r):
        cl = self.contact_list()
        now = time.time()
        h1 = sum(1 for c in cl if now - (c.get("last_advert") or 0) < 3600)
        h24 = sum(1 for c in cl if now - (c.get("last_advert") or 0) < 86400)
        reps = sum(1 for c in cl if c.get("type") == 2)
        self.panel(r, AMBER)
        self.tile_head(r, "Nodes", AMBER, f"{len(cl)} known")
        S = self.S
        self.text(str(h24), (r.x + S(20), r.y + S(46)), "big", AMBER)
        self.text("heard 24h", (r.x + S(24) + self.f["big"].width(str(h24)), r.y + S(74)), "small", DIM)
        self.text(f"{h1} in last hour  ·  {reps} repeaters", (r.x + S(20), r.y + S(118)), "small", DIM,
                  maxw=r.w - S(40))
        self.hits.append((r, ("screen", "nodes")))





    def clock_frame(self):
        """Redraw just the clock tile (its seconds tick) between full frames."""
        r = getattr(self, "clock_rect", None)
        if not r:
            return
        hits, self.hits = self.hits, []
        self.scr.blit(self.bg, r, r)
        self.home_clock(r)
        self.hits = hits
        self.draw_hud()
        pygame.display.update(r)
        if self.hud_rect:
            pygame.display.update(self.hud_rect)
        self.draw_count = getattr(self, "draw_count", 0) + 1



    def home_nearby_tile(self, r):
        self.panel(r, GREEN)
        return self.home_nearby(r)

    def home_nearby(self, r):
        """The nearby nodes as a list, nearest first, with distances."""
        S = self.S
        loc = self.e.self_loc
        rows = []
        if loc:
            for c in self.located():
                d, b = self.dist_bearing(loc, (c["adv_lat"], c["adv_lon"]))
                rows.append((d * 0.621371, b, c))
            rows.sort(key=lambda t: t[0])
            sub = f"nearest first  ·  {len(rows)} with a location"
        else:
            for c in self.contact_list():
                n = c.get("out_path_len")
                rows.append((n if isinstance(n, int) and n >= 0 else 99, None, c))
            rows.sort(key=lambda t: t[0])
            sub = "by hops  ·  set your location for distances"
        self.tile_head(r, "Nodes by distance", GREEN, sub)
        y = r.y + S(64)
        step = S(34)
        fit = max(1, (r.bottom - S(14) - y) // step)
        shown = rows[:fit - 1] if len(rows) > fit else rows
        pts = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]
        for d, b, c in shown:
            col = {1: CYAN, 2: AMBER, 3: PURPLE, 4: GREEN}.get(c.get("type"), CYAN)
            row = pygame.Rect(r.x + S(14), y - S(3), r.w - S(28), step)
            self.dot(col, (r.x + S(30), y + S(13)), S(6))
            self.text(self.e.cname(c), (r.x + S(48), y), "body", TEXT, maxw=r.w - S(250))
            if b is not None:
                lab = (f"{d:.1f} mi" if d < 10 else f"{d:.0f} mi") + "  " + pts[int((b + 22.5) // 45) % 8]
            else:
                lab = "unknown" if d == 99 else "direct" if d == 0 else f"{int(d)} hop" + ("s" if d > 1 else "")
            self.text(lab, (r.right - S(22), y), "body", DIM, "topright")
            self.hits.append((row, ("node", c)))
            y += step
        if len(rows) > len(shown):
            self.text(f"+ {len(rows) - len(shown)} more - see the Nodes screen", (r.x + S(48), y), "small", FAINT)
        elif not rows:
            self.text("No nodes heard yet", (r.x + S(48), y), "body", FAINT)


    def home_radio(self, r):
        e = self.e
        rc = getattr(e, "radio_cfg", {}) or {}
        info = (getattr(e.mc, "self_info", None) or {}) if e.mc else {}
        di = e.dev_info or {}
        self.panel(r, PURPLE)
        self.tile_head(r, "Radio", PURPLE, "  ".join(x for x in (di.get("model") or "",
                                                                   (di.get("ver") or "").split("-")[0]) if x))
        S = self.S
        rows = [("Freq", f"{rc.get('freq') or info.get('radio_freq') or 0:.3f} MHz"),
                ("Mode", f"BW{info.get('radio_bw', '?')} SF{info.get('radio_sf', '?')} CR{info.get('radio_cr', '?')}"),
                ("Path/ACK", f"{rc.get('path_hash', '?')}-byte / {'double' if rc.get('multi_acks') else 'single'}"),
                ("TX power", f"{info.get('tx_power', '?')} dBm")]
        y = r.y + S(52)
        for k, v in rows:
            self.text(k, (r.x + S(20), y), "small", FAINT)
            self.text(v, (r.x + S(130), y), "small", TEXT, maxw=r.w - S(150))
            y += S(32)
        self.hits.append((r, ("screen", "radio")))

    @staticmethod
    def heat(f):
        """Green -> yellow -> red for f in 0..1 (same ramp as the phone app)."""
        x = max(0.0, min(1.0, f))
        g, y, r = (48, 209, 88), (255, 214, 10), (216, 37, 59)
        a, b, t = (g, y, x / 0.5) if x < 0.5 else (y, r, (x - 0.5) / 0.5)
        return tuple(int(a[i] + (b[i] - a[i]) * t) for i in range(3))

    def gauge_band(self, cx, cy, r_out, r_in, f0, f1, color):
        """A slice of the half-circle dial; f0..f1 are fractions 0..1 of the scale, left to right over the top."""
        n = 14
        pts = []
        for k in range(n + 1):
            ang = math.pi * (1 - (f0 + (f1 - f0) * k / n))
            pts.append((cx + r_out * math.cos(ang), cy - r_out * math.sin(ang)))
        for k in range(n, -1, -1):
            ang = math.pi * (1 - (f0 + (f1 - f0) * k / n))
            pts.append((cx + r_in * math.cos(ang), cy - r_in * math.sin(ang)))
        pygame.draw.polygon(self.scr, color, pts)

    def home_traffic(self, r):
        """Packets-per-minute speedometer (average of the last 5 minutes, dial scales with the busiest minute of
        the last 15), noise now / floor / peak, and the on-the-air breakdown."""
        st = self.stats()
        S = self.S
        g = self.e.traffic_gauge()
        rate, scale = g["rate"], g["scale"]
        hc = self.heat(g["heat"])
        self.panel(r, CYAN)
        self.tile_head(r, "Traffic", hc, f"{rate}/min")
        def v(x):
            return "--" if x is None else f"{x:.0f}"
        self.text(f"now {v(g.get('now'))} · floor {v(g.get('floor'))} · peak {v(g.get('peak'))} · last {g['mins']} min",
                  (r.x + S(20), r.y + S(50)), "tiny", DIM, maxw=r.w - S(40))
        cats = [(n, c, g["cats"][k]) for n, c, k in (("Adverts", AMBER, "adv"), ("Messages", BLUE, "msg"),
                                                      ("Acks", DIM, "ack"), ("Other", CYAN, "oth")) if g["cats"][k]]
        total = sum(c[2] for c in cats)
        show_bk = total > 0 and r.h >= S(400)
        bk_h = (S(30) + S(22) * len(cats)) if show_bk else 0
        top = r.y + S(76)
        room = r.bottom - S(136) - bk_h - top
        rad = int(max(S(30), min(r.w * 0.34, room * 0.88)))
        cx, cy = r.centerx, top + rad + S(4)
        thick = max(S(10), rad // 4)
        for f0, f1, c in ((0, .25, GREEN), (.25, .75, AMBER), (.75, 1, RED)):
            self.gauge_band(cx, cy, rad, rad - thick, f0, f1, c)
        ang = math.pi * (1 - min(rate, scale) / float(scale))
        tip = (cx + (rad - thick * 0.4) * math.cos(ang), cy - (rad - thick * 0.4) * math.sin(ang))
        pygame.draw.line(self.scr, (245, 245, 250), (cx, cy), tip, max(2, S(5)))
        pygame.draw.circle(self.scr, (245, 245, 250), (cx, cy), max(4, S(9)))
        self.text(str(rate), (cx, cy + S(14)), "big", TEXT, "midtop")
        ty = cy + S(14) + self.f["big"].main.get_height()
        self.text("packets / min", (cx, ty), "small", DIM, "midtop")
        if show_bk:
            y = ty + S(34)
            x0, w = r.x + S(20), r.w - S(40)
            pygame.draw.rect(self.scr, (40, 40, 48), (x0, y, w, S(14)), border_radius=S(4))
            xx = x0
            for i, (n, c, k) in enumerate(cats):
                ww = w - (xx - x0) if i == len(cats) - 1 else int(w * k / total)
                pygame.draw.rect(self.scr, c, (xx, y, ww, S(14)))
                xx += ww
            y += S(24)
            for n, c, k in cats:
                pygame.draw.circle(self.scr, c, (x0 + S(6), y + S(9)), S(5))
                self.text(n, (x0 + S(20), y), "tiny", TEXT)
                self.text(f"{100 * k // total}% · {k}", (x0 + w, y), "tiny", DIM, "topright")
                y += S(22)
        up = st.get("uptime_secs") or 0
        duty = 100 * (st.get("tx_air_secs") or 0) / up if up else 0
        self.text(f"rx {st.get('recv', 0)} · tx {st.get('sent', 0)} · airtime {duty:.1f}%", (r.x + S(20), r.bottom - S(26)),
                  "tiny", FAINT, maxw=r.w - S(40))
        self.hits.append((r, ("packets",)))

    def pi_rows(self, pi, short=False):
        """(label, value, colour) rows describing the Pi: shared by the Home tile and the System screen."""
        t, trips = pi.get("temp"), pi.get("usb_trips", 0)
        rows = []
        cpu = pi.get("cpu")
        tt = f"{t:.0f}°C" if t is not None else ""
        cpus = pi.get("cpus") or []
        busy = (" · ".join(f"{c:.0f}" for c in cpus) + "%") if cpus else (f"{cpu:.0f}% busy" if cpu is not None else "")
        cpu_txt = "  ·  ".join(x for x in (busy, tt) if x) or "-"
        if not short and pi.get("load") is not None:
            cpu_txt += f"  ·  load {pi['load']:.2f} ({pi.get('cores', 1)} cores)"
        rows.append(("CPU cores" if cpus else "CPU", cpu_txt, RED if (t or 0) > 75 or (cpu or 0) > 90 or max(cpus or [0]) > 95 else AMBER if (t or 0) > 65 else TEXT))
        if pi.get("mem_total"):
            used, tot = pi["mem_used"], pi["mem_total"]
            pct = 100 * used / tot
            txt = f"{used:.0f} / {tot:.0f} MB  ({pct:.0f}%)"
            if not short and pi.get("swap_used", 0) > 1:
                txt += f"  ·  swap {pi['swap_used']:.0f} MB"
            rows.append(("Memory", txt, RED if pct > 90 else AMBER if pct > 75 else TEXT))
        if pi.get("disk_total"):
            free, tot = pi["disk_free"], pi["disk_total"]
            rows.append(("Disk", f"{free:.1f} GB free of {tot:.0f} GB", RED if free < 0.5 else AMBER if free < 2 else TEXT))
        rows.append(("Uptime", self.e.dur(pi.get("uptime", 0)), TEXT))
        ip = pi.get("ip")
        net = ip or "offline"
        if ip and pi.get("wifi_dbm") is not None:
            w = pi["wifi_dbm"]
            net += f"  ·  Wi-Fi {w} dBm" + ("" if short else ("  (good)" if w > -60 else "  (fair)" if w > -70 else "  (weak)"))
        rows.append(("Network" if not short else "IP", net,
                     AMBER if not ip or (pi.get("wifi_dbm") or 0) < -72 else TEXT))
        th = pi.get("throttled") or 0
        if trips:
            pw, pc = f"{trips} USB over-current trips", RED
        elif th & 0x1:
            pw, pc = "UNDER-VOLTAGE now - use a better power supply", RED
        elif th & 0x6:
            pw, pc = "slowed down (heat or power)", AMBER
        elif th & 0x10000:
            pw, pc = "OK now (low voltage seen since boot)", AMBER
        else:
            pw, pc = "OK", GREEN
        rows.append(("Power", pw, pc))
        return rows

    def home_system(self, r):
        pi = self.e.pi or {}
        self.panel(r, BLUE)
        S = self.S
        cpus = pi.get("cpus") or []
        t = pi.get("temp")
        model = (pi.get("model") or "this Pi").split(" Model")[0]
        self.tile_head(r, "System", BLUE, f"{model}  ·  {t:.0f}°C" if (cpus and t is not None) else (pi.get("model") or "this Pi"))
        rows = self.pi_rows(pi, short=True)
        y = r.y + S(52)
        if cpus:
            rows = rows[1:]                                   # the CPU row is replaced by one bar per core
            cstep = max(S(20), min(S(28), (r.h - S(52) - S(26) * len(rows) - S(14)) // len(cpus)))
            bx0, bx1 = r.x + S(62), r.right - S(70)
            for i, c in enumerate(cpus):
                col = GREEN if c < 50 else AMBER if c < 80 else RED
                self.text(f"C{i + 1}", (r.x + S(20), y + cstep // 2 - S(2)), "tiny", FAINT, "midleft")
                bar = pygame.Rect(bx0, y + cstep // 2 - S(7), bx1 - bx0, S(14))
                pygame.draw.rect(self.scr, tuple(int(v * 0.28) for v in col), bar, border_radius=S(7))
                if c >= 1:
                    fill = bar.copy()
                    fill.w = max(S(14), int(bar.w * min(c, 100) / 100))
                    pygame.draw.rect(self.scr, col, fill, border_radius=S(7))
                self.text(f"{c:.0f}%", (r.right - S(20), y + cstep // 2 - S(2)), "tiny", col, "midright")
                y += cstep
            procs = pi.get("procs") or []
            if procs:                                         # who is using the CPU: one stacked bar plus a legend
                cols = (CYAN, PURPLE, AMBER, MAGENTA)
                sb = pygame.Rect(r.x + S(20), y + S(4), r.w - S(40), S(12))
                strip = pygame.Surface(sb.size, pygame.SRCALPHA)       # draw flat, then round the whole strip once
                strip.fill(tuple(int(q * 0.2) for q in CYAN) + (255,))
                x = 0.0
                for i, pr in enumerate(procs):
                    w = max(S(3), sb.w * min(pr["p"], 100) / 100)
                    x0, x1 = int(round(x)), min(sb.w, int(round(x + w)))
                    if x1 > x0:
                        strip.fill(tuple(cols[i % 4])[:3] + (255,), (x0, 0, x1 - x0, sb.h))
                        if x0 > 0:                                      # thin dark seam so neighbours stay distinct
                            strip.fill((0, 0, 0, 255), (x0, 0, 1, sb.h))
                    x += w
                    if x >= sb.w:
                        break
                mask = pygame.Surface(sb.size, pygame.SRCALPHA)
                pygame.draw.rect(mask, (255, 255, 255, 255), mask.get_rect(), border_radius=S(6))
                strip.blit(mask, (0, 0), special_flags=pygame.BLEND_RGBA_MIN)
                self.scr.blit(strip, sb.topleft)
                y += S(22)
                colw = (r.w - S(40)) // 2
                for i, pr in enumerate(procs):
                    lx = r.x + S(20) + (i % 2) * colw
                    ly = y + (i // 2) * S(20)
                    self.dot(cols[i % 4], (lx + S(5), ly + S(8)), S(5))
                    self.text(f"{pr['n']}", (lx + S(16), ly + S(1)), "tiny", TEXT, maxw=colw - S(70))
                    self.text(f"{pr['p']:.0f}%", (lx + colw - S(12), ly + S(1)), "tiny", cols[i % 4], "topright")
                y += S(20) * ((len(procs) + 1) // 2) + S(4)
            y += S(4)
        step = max(S(21), min(S(22), (r.bottom - S(12) - y) // max(1, len(rows))))
        for k, v, col in rows:
            self.text(k, (r.x + S(20), y), "small", FAINT)
            self.text(v, (r.x + S(120), y), "small", col, maxw=r.w - S(140))
            y += step
        self.hits.append((r, ("screen", "system")))

    @staticmethod
    def dist_bearing(a, b):
        la1, lo1 = map(math.radians, a)
        la2, lo2 = map(math.radians, b)
        d = 2 * 6371 * math.asin(math.sqrt(math.sin((la2 - la1) / 2) ** 2 +
                                           math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2))
        brg = (math.degrees(math.atan2(math.sin(lo2 - lo1) * math.cos(la2),
                                       math.cos(la1) * math.sin(la2) -
                                       math.sin(la1) * math.cos(la2) * math.cos(lo2 - lo1))) + 360) % 360
        return d, brg

    # -------------------------------------------------- CHAT
    def draw_chat(self):
        e = self.e
        c = self.content_rect()
        S = self.S
        lw = S(380)
        lr = pygame.Rect(c.x, c.y, lw, c.h)
        self.panel(lr, PURPLE)
        y = lr.y + S(16) - self.list_scroll
        rowh = S(64)
        clip = self.scr.get_clip()
        self.scr.set_clip(lr.inflate(-S(4), -S(4)))
        for title, kind in (("CHANNELS", "ch"), ("DIRECT", "dm")):
            items = [cv for cv in e.order if cv.kind == kind]
            if kind == "dm":                         # only starred contacts (plus the open chat and unread ones)
                items = [cv for cv in items if e.is_fav(cv.key[3:]) or cv is e.current or cv.unread]
                items.sort(key=lambda cv: not e.is_fav(cv.key[3:]))
            self.text(f"{title}  {len(items)}", (lr.x + S(20), y + S(6)), "head", AMBER)
            y += S(36)
            if kind == "dm" and not items:
                self.text("Star a node (Nodes screen) to list it here", (lr.x + S(20), y), "tiny", DIM, maxw=lw - S(40))
                y += S(30)
            for cv in items:
                row = pygame.Rect(lr.x + S(8), y, lw - S(16), rowh - S(4))
                if cv is e.current:
                    hl = pygame.Surface(row.size, pygame.SRCALPHA)
                    pygame.draw.rect(hl, (*CYAN, 45), (0, 0, *row.size), border_radius=S(12))
                    self.scr.blit(hl, row.topleft)
                self.text(("★ " if cv.kind == "dm" and e.is_fav(cv.key[3:]) else "") + cv.label
                          + ("  🔕" if e.is_muted(cv.key) else ""),
                          (row.x + S(14), row.y + S(6)), "bodyb", CYAN if cv.kind == "ch" else TEXT,
                          maxw=row.w - S(70))
                last = e.last_shown(cv)
                if last:
                    prev = ("you: " if last["dir"] == "out" else (f"{self.e.sender_name(last['who'])}: " if last["who"] and cv.kind == "ch" else "")) + core.display_text(last["text"])
                    self.text(prev, (row.x + S(14), row.y + S(34)), "tiny", DIM, maxw=row.w - S(80))
                    self.text(e.ago(last["ts"]).replace(" ago", ""), (row.right - S(12), row.y + S(8)), "tiny", FAINT, "topright")
                if cv.unread:
                    self.dot(MAGENTA, (row.right - S(24), row.y + S(40)), S(12))
                    self.text(str(cv.unread), (row.right - S(24), row.y + S(40)), "tiny", TEXT, "center")
                self.hits.append((row, ("select", cv.key)))
                if cv.kind == "dm":                  # pencil: give this contact a nickname
                    pr = pygame.Rect(0, 0, S(34), S(30))
                    pr.center = (row.right - (S(58) if cv.unread else S(24)), row.y + S(40))
                    hot = pr.collidepoint(self.mouse_pos()) if hasattr(self, "mouse_pos") else False
                    self.text("✎", pr.center, "body", CYAN if hot else DIM, "center")
                    self.hits.append((pr, ("nick_chat", cv.key)))
                y += rowh
            y += S(10)
        reps = [ct for ct in (self.contact_list() if e.favs else [])      # starred repeaters / rooms / sensors
                if ct.get("type") in (2, 3, 4) and e.is_fav(ct.get("public_key"))]
        if reps:
            self.text(f"REPEATERS  {len(reps)}", (lr.x + S(20), y + S(6)), "head", AMBER)
            y += S(36)
            tname = {2: "repeater", 3: "room", 4: "sensor"}
            for ct in reps:
                row = pygame.Rect(lr.x + S(8), y, lw - S(16), S(52))
                self.text("★ " + e.cname(ct), (row.x + S(14), row.y + S(4)), "bodyb", TEXT, maxw=row.w - S(40))
                self.text(f"{tname.get(ct.get('type'), '')}  -  click for tools, telemetry and login",
                          (row.x + S(14), row.y + S(30)), "tiny", DIM, maxw=row.w - S(30))
                self.hits.append((row, ("node", ct)))
                y += S(56)
            y += S(10)
        self.list_max = max(0, y + self.list_scroll - lr.bottom + S(20))
        self.scr.set_clip(clip)

        cr = pygame.Rect(lr.right + S(16), c.y, c.right - lr.right - S(16), c.h)
        self.panel(cr, CYAN)
        cv = e.current
        if not cv:
            self.text("Waiting for the radio…", cr.center, "body", DIM, "center")
            return
        tr = self.text(cv.label, (cr.x + S(24), cr.y + S(18)), "title", TEXT, maxw=cr.w * 0.42)
        bx = cr.right - S(24)
        muted = e.is_muted(cv.key)
        bw = S(150)
        bx -= bw
        self.button((bx, cr.y + S(12), bw, S(44)), "🔕 Muted" if muted else "🔔 Sound", ("snd_sheet", cv.key),
                    AMBER if muted else DIM)
        if cv.kind == "dm":
            arc = e.auto_rc == cv.key
            bx -= S(190)
            self.button((bx, cr.y + S(12), S(180), S(44)), "● Auto RC'd" if arc else "RC'd options", ("rc_sheet", cv.key),
                        GREEN if arc else DIM)
            bx -= S(150)
            self.button((bx, cr.y + S(12), S(140), S(44)), "QR code", ("chat_qr", cv.key), CYAN)
            bx -= S(170)
            self.button((bx, cr.y + S(12), S(160), S(44)), "✎ Rename", ("nick_chat", cv.key), MAGENTA)
            self.hits.append((tr, ("nick_chat", cv.key)))
        sub = "channel" if cv.kind == "ch" else "direct message"
        if cv.kind == "dm":
            ct = e.fresh_contact(cv)
            sub += f"  ·  {e.route_text(ct)}"
            dist = e.distance_text(ct)
            if dist and dist != "set my_location":
                sub += f"  ·  {dist}"
        self.text(sub, (bx - S(16), cr.y + S(26)), "small", DIM, "topright",
                  maxw=max(S(60), bx - S(16) - max(tr.right, cr.x + S(24)) - S(24)))
        pygame.draw.line(self.scr, (*CYAN, 80), (cr.x + S(20), cr.y + S(66)), (cr.right - S(20), cr.y + S(66)))

        ir = pygame.Rect(cr.x + S(20), cr.bottom - S(78), cr.w - S(40), S(58))
        area = pygame.Rect(cr.x + S(16), cr.y + S(72), cr.w - S(32), ir.y - cr.y - S(84))
        self.draw_bubbles(cv, area)
        self.draw_input(ir, cv)

    def wrap(self, text, font, maxw):
        key = (text, font, int(maxw))
        hit = self.wraps.get(key)
        if hit is None:
            hit = self._wrap(text, font, maxw)
            if len(self.wraps) > 3000:
                self.wraps.clear()
            self.wraps[key] = hit
        return hit

    def _wrap(self, text, font, maxw):
        f = self.f[font]
        words, lines, cur = text.split(" "), [], ""
        for w in words:
            t = (cur + " " + w) if cur else w
            if f.main.size(t)[0] <= maxw:
                cur = t
            else:
                if cur:
                    lines.append(cur)
                while f.main.size(w)[0] > maxw and len(w) > 1:
                    cut = len(w)
                    while cut > 1 and f.main.size(w[:cut])[0] > maxw:
                        cut -= 1
                    lines.append(w[:cut])
                    w = w[cut:]
                cur = w
        lines.append(cur)
        return lines

    def draw_bubbles(self, cv, area):
        S = self.S
        maxw = int(area.w * 0.66)
        blocks = []
        last_day = None
        for m in self.e.shown(cv):
            day = time.strftime("%A %b %d", time.localtime(m["ts"]))
            if day != last_day:
                blocks.append(("day", day, S(40)))
                last_day = day
            lines = self.wrap(core.display_text(m["text"]), "body", maxw - S(36))
            h = len(lines) * self.f["body"].main.get_linesize() + S(54)
            blocks.append(("msg", (m, lines), h))
        total = sum(b[2] for b in blocks)
        self.chat_max = max(0, total - area.h)
        self.chat_scroll = max(0, min(self.chat_scroll, self.chat_max))
        y = area.bottom - total + self.chat_scroll
        clip = self.scr.get_clip()
        self.scr.set_clip(area)
        lh = self.f["body"].main.get_linesize()
        for kind, data, h in blocks:
            if y + h < area.y or y > area.bottom:
                y += h
                continue
            if kind == "day":
                self.text(data, (area.centerx, y + S(20)), "tiny", FAINT, "center")
            else:
                m, lines = data
                out = m["dir"] == "out"
                bw = min(maxw, max(self.f["body"].width(ln) for ln in lines) + S(36))
                bw = max(bw, S(200))
                bx = area.right - bw - S(8) if out else area.x + S(8)
                br = pygame.Rect(bx, y + S(26), bw, h - S(34))
                s = pygame.Surface(br.size, pygame.SRCALPHA)
                light = sum(TEXT[:3]) < 300                       # light theme: dark text
                col = (10, 132, 255, 255) if out else ((233, 233, 235, 255) if light else (44, 44, 46, 245))   # iOS blue / grey
                pygame.draw.rect(s, col, (0, 0, *br.size), border_radius=S(20))
                self.scr.blit(s, br.topleft)
                who = self.e.who_label(m, cv)
                meta = core.hm(m["ts"])
                if not out:
                    bits = []
                    if m.get("snr") is not None:
                        bits.append(f"{m['snr']:+.1f} dB")
                    if m.get("hops") is not None:
                        bits.append("direct" if m["hops"] == 0 else f"{m['hops']} hop")
                    if m.get("route"):
                        rt = m["route"]
                        bits.append("via " + " › ".join(rt[:4]) + (" …" if len(rt) > 4 else ""))
                    if m.get("copies"):
                        bits.append(f"received {m['copies']}×")
                    if m.get("rcd"):
                        bits.append({"ok": "✓✓ RC'd", "FAIL": "RC'd failed"}.get(m["rcd"], "✓ RC'd"))
                    if bits:
                        meta += "  ·  " + "  ".join(bits)
                if out:
                    st = m.get("st") or ""
                    mark = {"ok": "✓✓ delivered", "sent": "✓ sent", "..": "… sending",
                            "?": "? not confirmed - tap to resend", "FAIL": "! failed - tap to resend",
                            "wait": f"⏳ waiting for {cv.name} - resends when heard",
                            "re": "✓ they replied - probably received"}.get(st, "")
                    if st == "ok" and m.get("rc"):
                        mark = "✓✓ RC'd"
                    elif m.get("auto") and st in ("ok", "sent", "?", ".."):
                        mark = "auto" + ("  ·  " + mark if mark else "")
                    meta += f"  ·  {mark}" if mark else ""
                    self.text(meta, (br.right - S(4), y + S(2)), "tiny",
                              RED if st == "FAIL" else AMBER if st in ("?", "wait") else DIM, "topright")
                    if m.get("id") and ((cv.kind == "dm" and st in ("?", "FAIL", "wait")) or
                                        (cv.kind == "ch" and st == "FAIL")):
                        self.hits.append((br.clip(area), ("resend", m["id"])))
                else:
                    wh = m.get("who") or ""
                    can_reply = bool(wh and wh != "me" and (cv.kind == "ch" or (cv.kind == "dm" and wh != cv.name)))
                    t = self.text(who, (br.x + S(4), y + S(2)), "small", name_color(who))
                    self.text(meta + ("  ·  ↩ reply" if can_reply else ""), (t.right + S(12), y + S(4)), "tiny", FAINT)
                    if can_reply:
                        self.hits.append((br.clip(area), ("reply", wh, m["text"])))
                ty = br.y + S(10)
                for ln in lines:
                    self.text(ln, (br.x + S(18), ty), "body", (255, 255, 255) if out else TEXT)
                    ty += lh
            y += h
        self.scr.set_clip(clip)
        if self.chat_scroll:
            self.pill(f"↓ {self.chat_scroll // max(1, lh)} lines newer below — PgDn",
                      (area.centerx, area.bottom - S(10)), AMBER, anchor="midbottom")

    def draw_input(self, ir, cv):
        S = self.S
        s = pygame.Surface(ir.size, pygame.SRCALPHA)
        pygame.draw.rect(s, INPUT_BG, (0, 0, *ir.size), border_radius=S(14))
        pygame.draw.rect(s, (*CYAN, 180), (0, 0, *ir.size), 2, border_radius=S(14))
        self.scr.blit(s, ir.topleft)
        sendr = pygame.Rect(ir.right - S(130), ir.y + S(8), S(118), ir.h - S(16))
        rcr = pygame.Rect(sendr.x - S(112), ir.y + S(8), S(100), ir.h - S(16))
        self.type_rects.append(pygame.Rect(ir.x, ir.y, rcr.x - ir.x, ir.h))
        self.button(sendr, "SEND", ("send",), MAGENTA, bool(self.buf.strip()))
        self.button(rcr, "RC'd", ("quick", "RC'd"), GREEN, self.e.connected)
        sendr = rcr                                   # the counter and text field end before the quick button
        nparts = len(core.split_text(self.buf)) if len(self.buf.encode()) > core.MAX_LEN else 1
        cnt = f"{len(self.buf)}/{core.MAX_LEN}" + (f"  ·  sends as {nparts}" if nparts > 1 else "")
        self.text(cnt, (sendr.x - S(14), ir.centery), "tiny", AMBER if nparts > 1 else FAINT, "midright")
        tw = sendr.x - ir.x - S(110)
        tx = ir.x + S(20)
        f = self.f["body"]
        if not self.buf:
            self.text(f"Message {cv.label}   ·   /join #name   /help", (tx, ir.centery), "body", FAINT, "midleft",
                      maxw=tw)
            cx = tx
        else:
            start = 0
            while f.width(self.buf[start:self.cur]) > tw - S(10):
                start += 1
            vis = self.buf[start:]
            while vis and f.width(vis) > tw:
                vis = vis[:-1]
            self.text(vis, (tx, ir.centery), "body", TEXT, "midleft")
            cx = tx + f.width(self.buf[start:self.cur]) if self.cur > start else tx
        if int(time.time() * 2) % 2 == 0:
            pygame.draw.line(self.scr, CYAN, (cx + 1, ir.centery - S(15)), (cx + 1, ir.centery + S(15)), 2)

    # -------------------------------------------------- NODES
    COLS = [("fav", "★", 0.04), ("name", "Name", 0.24), ("type", "Type", 0.11), ("route", "Route", 0.19),
            ("heard", "Heard", 0.12), ("dist", "Distance", 0.11), ("where", "Stored", 0.08), ("key", "Key", 0.11)]


    # ---------------- Outpost: a listen-only observer view
    OP_TYPES = {1: "companion", 2: "repeater", 3: "room", 4: "sensor"}

    OP_TYPES = {1: "companion", 2: "repeater", 3: "room", 4: "sensor"}

    def outpost_data(self):
        return self.e.outpost_data()

    def op_feed_line(self, p):
        return self.e.op_feed_line(p)

    @staticmethod
    def op_ago(ts):
        d = max(0, time.time() - ts)
        return "now" if d < 10 else f"{int(d)}s" if d < 60 else f"{int(d // 60)}m" if d < 3600 else \
            f"{int(d // 3600)}h" if d < 86400 else f"{int(d // 86400)}d"

    @staticmethod
    def fw_is_exp(b):
        """A custom build published with 'experimental' in its label or file name."""
        return "experimental" in (str(b.get("label", "")) + " " + str(b.get("name", ""))).lower()

    def fl_exp_list(self):
        return [b for b in self.e.fw_boards(1) if self.fw_is_exp(b)]

    def fl_exp_pick(self):
        """The experimental build chosen in the Flasher's Experimental drop-down, or None."""
        fl = getattr(self, "fl", None) or {}
        exp = self.fl_exp_list()
        x = fl.get("x", 0)
        return exp[x - 1] if 0 < x <= len(exp) else None

    def fl_state(self):
        """What the Flasher page has selected: radio, source (official / custom) and board."""
        e = self.e
        fl = getattr(self, "fl", None)
        if fl is None:
            fl = self.fl = {"p": 0, "s": 0, "b": 0, "auto": True, "t": 0, "ports": [], "pinit": False}
        if time.time() - fl["t"] > 2:
            fl["t"], fl["ports"] = time.time(), e.fw_ports()
        ports = fl["ports"]
        if ports and not fl.get("pinit"):          # with a second radio plugged in, start on that one: it is the one to update
            fl["pinit"] = True
            fl["p"] = next((i for i, p in enumerate(ports) if not p["mine"]), 0)
        fl["p"] = min(fl["p"], max(0, len(ports) - 1))
        port = ports[fl["p"]] if ports else None
        boards = e.fw_boards(fl["s"])
        if fl["s"]:
            boards = [b for b in boards if not self.fw_is_exp(b)]          # experimental builds have their own drop-down
        exp = self.fl_exp_list()
        fl["x"] = min(fl.get("x", 0), len(exp))
        if fl["auto"]:
            hints = [port["label"]] if port else []
            if port and port["mine"] and (getattr(e, "fw", None) or {}).get("model"):
                hints.insert(0, e.fw["model"])
            g = e.fw_guess(boards, *hints) if hints else None
            fl["b"] = g if g is not None else 0
            fl["guessed"] = g is not None
        fl["b"] = min(fl["b"], max(0, len(boards) - 1))
        board = boards[fl["b"]] if boards else None
        return fl, ports, port, boards, board

    def fl_job(self, board, exp, fl):
        e = self.e
        return {"label": board["label"] + ("" if exp else " " + str((getattr(e, "fwc", None) or {}).get("version") or "") if fl["s"]
                                           else " " + str((getattr(e, "fw", None) or {}).get("latest") or "")),
                "name": board.get("name") or (board["label"] + ".zip"), "url": board.get("url", ""),
                "size": board.get("size", 0), "sha256": board.get("sha256", "")}

    def draw_flasher(self):
        c = self.content_rect()
        S = self.S
        e = self.e
        fw = getattr(e, "fw", None) or {}
        fl, ports, port, boards, board = self.fl_state()
        if not hasattr(self, "_fl_first"):
            self._fl_first = True
            asyncio.ensure_future(e.fw_custom_check())
            if not fw:
                asyncio.ensure_future(e.fw_check())
        self.panel(c, AMBER)
        self.text("Radio flasher", (c.x + S(24), c.y + S(16)), "title", TEXT)
        lw = int(c.w * 0.55)
        x0 = c.x + S(24)
        # --- selectors: a label above, then a drop-down field (tap it to open the list)
        def selector(y, label, value, key, n, col=CYAN):
            self.text(label, (x0, y), "tiny", DIM)
            r = pygame.Rect(x0, y + S(20), lw - S(24), S(54))
            is_open = fl.get("open") == key
            pygame.draw.rect(self.scr, _mix(PANEL[:3], col, 0.18) if is_open else INK, r, border_radius=S(10))
            pygame.draw.rect(self.scr, (*col, 200 if is_open else 110), r, max(1, S(2)), border_radius=S(10))
            self.text(value, (r.x + S(18), r.centery), "body", TEXT, "midleft", maxw=r.w - S(130))
            if n > 1:
                self.text(f"{n} choices", (r.right - S(56), r.centery), "tiny", FAINT, "midright")
            ax, ay = r.right - S(30), r.centery
            tri = [(ax - S(9), ay + S(4) if is_open else ay - S(4)), (ax + S(9), ay + S(4) if is_open else ay - S(4)),
                   (ax, ay - S(5) if is_open else ay + S(5))]
            pygame.draw.polygon(self.scr, col, tri)
            self.hits.append((r, ("fl_open", key)))
            sel_rects[key] = r
        sel_rects = {}
        pv = "No radio found. Plug one in with a USB cable" if not port else (
            port["label"] + ("   (in use by MeshHop)" if port["mine"] else "   (extra radio)" if any(q["mine"] for q in ports) else ""))
        exp = self.fl_exp_list()
        xb = self.fl_exp_pick()
        selector(c.y + S(66), "Radio to flash", pv, "p", len(ports))
        srcs = ["Official MeshCore release", "Custom firmware (Google Drive)"]
        selector(c.y + S(146), "Firmware", srcs[fl["s"]], "s", 2, AMBER if fl["s"] else CYAN)
        bv = board["label"] if board else ("No custom firmware yet" if fl["s"] else "Tap Check now to load the list")
        if xb:
            bv = "(not used - the experimental build below is chosen)"
        selector(c.y + S(226), "Board", bv, "b", len(boards), DIM if xb else GREEN)
        xv = xb["label"] if xb else ("None - use the Firmware and Board above" if exp else "None published yet")
        selector(c.y + S(306), "Experimental firmware  (untested builds)", xv, "x", len(exp) + 1 if exp else 0, RED)
        # --- what is selected
        y = c.y + S(392)
        fwc = getattr(e, "fwc", None) or {}
        if fl["s"]:
            info = (f"{fwc.get('name', '')} {fwc.get('version', '')}  {fwc.get('date', '')}".strip()
                    if fwc.get("name") else (fwc.get("err") or "Loading the list..."))
        else:
            cur = fw.get("cur")
            info = (f"Latest from MeshCore: {fw.get('latest', '?')}" + (f"   ·   your radio runs {cur}" if cur else "")
                    if fw.get("latest") else (fw.get("err") or "Not checked yet"))
        self.text(info, (x0, y), "body", TEXT, maxw=lw - S(24))
        yn = y + S(36)
        if boards and not fl.get("guessed") and port:
            self.text("Pick the board that matches your radio.", (x0, yn), "small", AMBER, maxw=lw - S(24))
            yn += S(30)
        if xb:
            self.text("EXPERIMENTAL - untested. Flash it only if you can recover the radio.", (x0, yn), "small", RED, maxw=lw - S(24))
            yn += S(30)
        shown = xb or board
        note = (shown or {}).get("notes") or (fwc.get("notes") if fl["s"] else "")
        if note:
            self.text("Release notes" + (f" · {shown['label']}" if shown else ""), (x0, yn), "bodyb", AMBER)
            yn += S(32)
            room = (c.bottom - S(110) - yn) // S(25)
            lines = [ln for para in str(note).split("\n") for ln in self.wrap(para, "small", lw - S(24))]
            for ln in lines[:max(1, room)]:
                self.text(ln, (x0, yn), "small", TEXT)
                yn += S(25)
        busy = getattr(e, "flashing", False)
        can = bool(port and (board or xb) and not busy)
        by = c.bottom - S(96)
        self.button((x0, by, S(210), S(66)), "Check now", ("fl_check",), CYAN)
        pick = xb or board
        cansave = bool(pick and pick.get("url") and not busy)
        have = bool(pick and e.fw_saved(self.fl_job(pick, bool(xb), fl)))
        self.button((x0 + S(222), by, S(300), S(66)), "Saved on Pi ✓" if have else "Download to Pi",
                    ("fl_save",) if cansave else ("noop",), PURPLE if cansave and not have else DIM if not have else GREEN)
        self.button((x0 + S(534), by, S(190), S(66)), "Bootloader...", ("blsheet",) if not busy else ("noop",), RED if not busy else DIM)
        self.button((x0 + S(736), by, lw - S(760), S(66)), "Flash selected", ("fl_go",) if can else ("noop",),
                    GREEN if can else DIM)
        # --- right: instructions + web flasher
        rx = c.x + lw + S(20)
        rw = c.right - rx - S(24)
        self.text("How to flash", (rx, c.y + S(70)), "bodyb", AMBER)
        steps = ["1. Plug the radio into a USB port on this Pi. It shows in the Radio list.",
                 "2. Choose the firmware: the official MeshCore release, or your own build from Google Drive.",
                 "3. Check the Board matches your radio, then tap Flash selected and confirm.",
                 "4. It takes about a minute. Don't unplug it. Settings, contacts and identity are kept.",
                 "5. Only nRF52 radios (RAK, T1000-E, Xiao nRF52) can be flashed here. Heltec and other ESP32 boards "
                 "use the web flasher below.",
                 "6. If a radio won't start its update, double-press its reset button and try again."]
        yy = c.y + S(108)
        for st in steps:
            for ln in self.wrap(st, "small", rw):
                self.text(ln, (rx, yy), "small", TEXT)
                yy += S(26)
            yy += S(6)
        url = fw.get("flasher", e.FW_FLASHER)
        self.text("Web flasher (every board): " + url, (rx, c.bottom - S(60)), "small", AMBER, maxw=rw - S(120))
        q = self.qr_surface(url, S(100))
        if q:
            self.scr.blit(q, (c.right - S(24) - q.get_width(), c.bottom - S(124)))
        # --- the open drop-down list, on top of everything
        k = fl.get("open")
        if k and k in sel_rects:
            opts = {"p": [p["label"] + ("   (in use by MeshHop)" if p["mine"] else "   (extra radio)" if any(q["mine"] for q in ports) else "") for p in ports],
                    "s": srcs, "b": [b["label"] for b in boards],
                    "x": (["None - use the Firmware and Board above"] + [b["label"] for b in exp]) if exp else []}[k]
            col = {"p": CYAN, "s": AMBER if fl["s"] else CYAN, "b": GREEN, "x": RED}[k]
            self.hits.append((pygame.Rect(0, 0, self.W, self.H), ("fl_close",)))       # a tap anywhere else closes it
            sr = sel_rects[k]
            rowh = S(46)
            room = max(3, (c.bottom - S(20) - (sr.bottom + S(6))) // rowh)
            vis = min(len(opts), room, 9) if opts else 1
            top = sr.bottom + S(6)
            pr = pygame.Rect(sr.x, top, sr.w, vis * rowh + S(8))
            pygame.draw.rect(self.scr, PANEL[:3], pr, border_radius=S(10))
            pygame.draw.rect(self.scr, col, pr, max(1, S(2)), border_radius=S(10))
            self.hits.append((pr, ("noop",)))                                            # taps inside don't close it
            if not opts:
                self.text("Nothing to choose yet", (pr.x + S(18), pr.y + S(4) + rowh // 2), "body", DIM, "midleft")
            fl["scroll"] = max(0, min(fl.get("scroll", 0), max(0, len(opts) - vis)))
            cur = fl.get(k, 0)
            for i in range(vis):
                j = fl["scroll"] + i
                if j >= len(opts):
                    break
                rr = pygame.Rect(pr.x + S(4), pr.y + S(4) + i * rowh, pr.w - S(8), rowh)
                if j == cur:
                    pygame.draw.rect(self.scr, _mix(PANEL[:3], col, 0.28), rr, border_radius=S(8))
                self.hits.append((rr, ("fl_pick", k, j)))
                self.text(opts[j], (rr.x + S(14), rr.centery), "body", TEXT if j == cur else DIM, "midleft", maxw=rr.w - S(28))
            if len(opts) > vis:
                self.text(f"{fl['scroll'] + 1}-{min(len(opts), fl['scroll'] + vis)} of {len(opts)}  ·  scroll for more",
                          (pr.right - S(12), pr.bottom + S(4)), "tiny", FAINT, "topright")
            fl["max_scroll"] = max(0, len(opts) - vis)

    def draw_outpost(self):
        c = self.content_rect()
        S = self.S
        e = self.e
        d = self.outpost_data()
        on = e.outpost()
        self.panel(c, GREEN)
        tr = self.text("Outpost  ·  listening", (c.x + S(24), c.y + S(16)), "title", TEXT)
        led = (int(time.time() * 2) % 2 == 0)
        pygame.draw.circle(self.scr, GREEN if led else DIM, (tr.right + S(26), c.y + S(36)), S(8))
        bw = S(330)
        self.button((c.right - S(24) - bw, c.y + S(14), bw, S(50)),
                    "Outpost mode: " + ("ON, no TX" if on else "off"), ("outpost",), GREEN if on else DIM)
        self.button((c.right - S(24) - bw - S(16) - S(170), c.y + S(14), S(170), S(50)), "Map", ("screen", "map"), CYAN)
        self.text("Who is out there? Who is still sending? Is my repeater repeating?",
                  (c.x + S(24), c.y + S(62)), "small", DIM, maxw=c.w - S(48))
        # --- stat boxes
        sy = c.y + S(100)
        stats = [("Heard 1 h", str(d["h1"]), GREEN), ("Heard 24 h", str(d["h24"]), CYAN),
                 ("Packets / min", str(d["per_min"]), AMBER),
                 ("Best SNR", f"{d['best']:+.1f}" if d["best"] is not None else "-", GREEN),
                 ("Weakest SNR", f"{d['worst']:+.1f}" if d["worst"] is not None else "-", RED)]
        gap = S(14)
        sw = (c.w - S(48) - gap * (len(stats) - 1)) // len(stats)
        for i, (lab, val, col) in enumerate(stats):
            r = pygame.Rect(c.x + S(24) + i * (sw + gap), sy, sw, S(86))
            pygame.draw.rect(self.scr, INK, r, border_radius=S(12))
            pygame.draw.rect(self.scr, (*col, 110), r, max(1, S(2)), border_radius=S(12))
            self.text(val, (r.x + S(16), r.y + S(8)), "title", col, maxw=r.w - S(24))
            self.text(lab, (r.x + S(16), r.y + S(56)), "tiny", DIM, maxw=r.w - S(24))
        if time.time() - getattr(e, "rstats_t", 0) > 20:
            asyncio.ensure_future(e.refresh_rstats())          # only while this tab is open
        rb = pygame.Rect(c.x + S(24), sy + S(98), c.w - S(48), S(48))
        pygame.draw.rect(self.scr, INK, rb, border_radius=S(10))
        pygame.draw.rect(self.scr, (*GREEN, 140), rb, max(1, S(2)), border_radius=S(10))
        lab = self.text("Radio", (rb.x + S(16), rb.y + S(10)), "bodyb", GREEN)
        self.text(e.rstats_line() or "waiting for the radio's statistics...",
                  (lab.right + S(18), rb.y + S(12)), "body", TEXT, maxw=rb.right - lab.right - S(34))
        # --- left: nodes heard
        top = sy + S(98) + S(48) + S(18)
        lw = int((c.w - S(72)) * 0.58)
        left = pygame.Rect(c.x + S(24), top, lw, c.bottom - S(24) - top)
        right = pygame.Rect(left.right + S(24), top, c.right - S(24) - left.right - S(24), left.h)
        ttl = self.text("Heard on the air", (left.x, left.y), "bodyb", TEXT)
        self.text("tap a heading to sort  ·  tap a node to see everything to and from it", (ttl.right + S(18), left.y + S(10)),
                  "tiny", FAINT, maxw=left.w - ttl.w - S(24))
        y = left.y + S(40)
        rh = S(40)
        cw = (0.40, 0.14, 0.10, 0.24, 0.12)
        cols = ("name", "type", "ts", "snr", "hops")
        for i, h in enumerate(("Node", "Type", "Last", "Signal", "Hops")):
            on_col = self.op_sort == cols[i]
            lab = h + ((" \u2193" if self.op_desc else " \u2191") if on_col else "")
            self.text(lab, (left.x + int(sum(cw[:i]) * left.w), y), "tiny", CYAN if on_col else FAINT)
            self.hits.append((pygame.Rect(left.x + int(sum(cw[:i]) * left.w), y - S(6), int(cw[i] * left.w), S(32)),
                              ("opsort", cols[i])))
        y += S(28)
        if not d["rows"]:
            self.text("Nothing heard yet. Adverts from nearby nodes will appear here.", (left.x, y), "small", DIM,
                      maxw=left.w)
        def skey(n):
            c = self.op_sort
            if c == "name":
                return (n["name"] or "~").lower()
            if c == "type":
                return n["type"] or 0
            if c == "snr":
                return n["snr"] if isinstance(n.get("snr"), (int, float)) else -999
            if c == "hops":
                return n.get("hops") or 0
            return n["ts"]
        rows = sorted(d["rows"], key=skey, reverse=self.op_desc)
        foc = self.op_focus or {}
        for n in rows:
            if y + rh > left.bottom:
                break
            x0 = [left.x + int(sum(cw[:i]) * left.w) for i in range(5)]
            fresh = time.time() - n["ts"] < 3600
            rrect = pygame.Rect(left.x - S(6), y - S(6), left.w + S(12), rh)
            if foc.get("mode") != "relay" and foc.get("key") == n.get("k12"):
                pygame.draw.rect(self.scr, _mix(PANEL[:3], CYAN, 0.22), rrect, border_radius=S(8))
            self.hits.append((rrect, ("opfocus", n.get("k12"), n["name"] or "")))
            self.text(n["name"] or "(unnamed)", (x0[0], y), "small", TEXT if fresh else DIM, maxw=int(cw[0] * left.w) - S(8))
            self.text(self.OP_TYPES.get(n["type"], "?"), (x0[1], y), "small", DIM, maxw=int(cw[1] * left.w) - S(8))
            self.text(self.op_ago(n["ts"]), (x0[2], y), "small", GREEN if fresh else FAINT)
            snr = n.get("snr")
            if isinstance(snr, (int, float)):
                f = max(0.0, min(1.0, (snr + 20) / 30))
                col = GREEN if snr >= 0 else AMBER if snr >= -10 else RED
                self.bar(pygame.Rect(x0[3], y + S(8), int(cw[3] * left.w) - S(70), S(14)), f, col)
                self.text(f"{snr:+.0f}", (x0[3] + int(cw[3] * left.w) - S(60), y), "small", col)
            else:
                self.text("-", (x0[3], y), "small", FAINT)
            self.text("direct" if not n.get("hops") else str(n["hops"]), (x0[4], y), "small", DIM)
            y += rh
        # --- right: relays + live feed
        self.text("Busiest relays (last hour)", (right.x, right.y), "bodyb", TEXT)
        y = right.y + S(40)
        if not d["relays"]:
            self.text("No relayed packets heard yet.", (right.x, y), "small", DIM, maxw=right.w)
            y += S(34)
        top_n = d["relays"][0][1] if d["relays"] else 1
        for h, cnt, ts, nm in d["relays"]:
            if foc.get("mode") == "relay" and foc.get("key") == h.lower():
                pygame.draw.rect(self.scr, _mix(PANEL[:3], AMBER, 0.22), pygame.Rect(right.x - S(6), y - S(5), right.w + S(12), S(32)), border_radius=S(8))
            self.hits.append((pygame.Rect(right.x - S(6), y - S(5), right.w + S(12), S(32)), ("opfocus_relay", h.lower(), nm or h[:4])))
            self.text(f"{h[:4]}  {nm}".strip(), (right.x, y), "small", TEXT, maxw=int(right.w * 0.45))
            self.bar(pygame.Rect(right.x + int(right.w * 0.48), y + S(8), int(right.w * 0.34), S(14)), cnt / top_n, AMBER)
            self.text(f"{cnt}", (right.right - S(50), y), "small", AMBER)
            y += S(34)
        y += S(10)
        self.button((right.x, y, S(250), S(44)), "Coverage ping", ("coverage",), DIM if on else GREEN)
        cov = (getattr(e, "coverage", None) or [None])[-1]
        if cov:
            best = max((h.get("snr") for h in cov["heard"] if isinstance(h.get("snr"), (int, float))), default=None)
            self.text(f"{self.op_ago(cov['ts'])} ago: {len(cov['heard'])} answered" + (f", best {best:+.0f} dB" if best is not None else ""),
                      (right.x + S(266), y + S(8)), "tiny", DIM, maxw=right.w - S(270))
        else:
            self.text("needs TX: turn Outpost mode off first" if on else "asks repeaters to answer; logged with your location",
                      (right.x + S(266), y + S(8)), "tiny", AMBER if on else FAINT, maxw=right.w - S(270))
        y += S(60)
        feed, total = d["feed"], None
        if foc.get("key"):
            allf = e.op_feed_filtered(foc)
            feed, total = allf[:60], len(allf)
            ttl = f"Feed: {foc.get('name') or foc['key'][:6].upper()}  ({total} heard)"
        else:
            ttl = "Live feed"
        self.text(ttl, (right.x, y), "bodyb", AMBER if foc.get("key") else TEXT,
                  maxw=right.w - S(190) - (S(160) if foc.get("key") else 0) - S(20))
        self.button((right.right - S(190), y - S(4), S(190), S(40)), "Full screen", ("feedfull",), CYAN)
        if foc.get("key"):
            self.button((right.right - S(190) - S(150), y - S(4), S(140), S(40)), "Show all", ("opclear",), AMBER)
        y += S(46)
        lh = S(24)
        if foc.get("key") and not feed:
            self.text("Nothing heard to or from it yet.", (right.x, y), "small", DIM, maxw=right.w)
        for p in feed:
            ls = self.wrap(self.op_feed_line(p), "tiny", right.w)[:4] or [""]        # long routes wrap, nothing is cut off
            if y + lh * len(ls) > right.bottom:
                break
            for i, ln in enumerate(ls):
                self.text(ln, (right.x + (S(26) if i else 0), y), "tiny", DIM)
                y += lh
            y += S(8)

    # -------------------------------------------------- Screen sleep (blank after no input)
    SLEEP_OPTS = ["off", "1", "2", "5", "10", "15", "30", "60"]

    def sleep_minutes(self):
        v = str(CFG.get("screen_sleep", "30")).strip().lower()      # default: 30 minutes
        return int(v) if v.isdigit() and int(v) > 0 else 0

    def sleep_label(self):
        m = self.sleep_minutes()
        return f"{m} min" if m else "off"

    def sleep_set(self, v):
        core.save_override({"screen_sleep": v})
        self.last_input = time.time()
        core.log("settings: screen sleep -> %s" % v)
        return "Screen sleep " + (f"after {v} min" if v != "off" else "off")

    def draw_sheet_scrsleep(self, sh):
        S = self.S
        cur = str(self.sleep_minutes() or "off")
        r = self.sheet_frame(1100, 620, BLUE, "Screen sleep", "blank the screen after no keyboard or mouse input")
        cols = 4
        gx, gy = r.x + S(32), r.y + S(120)
        cw = (r.w - S(64) - (cols - 1) * S(14)) // cols
        for i, k in enumerate(self.SLEEP_OPTS):
            lab = "Off" if k == "off" else f"{k} min"
            self.button((gx + (i % cols) * (cw + S(14)), gy + (i // cols) * S(96), cw, S(76)),
                        ("● " if k == cur else "") + lab, ("scrsleep_set", k), GREEN if k == cur else BLUE)
        self.text("Any key press, mouse move or click wakes it. The first touch only wakes the screen.",
                  (r.x + S(34), gy + 2 * S(96) + S(10)), "small", DIM, maxw=r.w - S(68))
        self.button((r.right - S(260), r.bottom - S(96), S(228), S(66)), "Cancel", ("sheet_close",), DIM)

    @staticmethod
    def drm_dpms(on):
        """Real monitor standby: set the DRM connector's DPMS property through the fd SDL already holds as master
        (vcgencmd display_power does nothing with the full-KMS driver this Pi uses)."""
        import ctypes
        import ctypes.util
        lib = ctypes.CDLL(ctypes.util.find_library("drm") or "libdrm.so.2")

        class Res(ctypes.Structure):
            _fields_ = [("count_fbs", ctypes.c_int), ("fbs", ctypes.c_void_p), ("count_crtcs", ctypes.c_int),
                        ("crtcs", ctypes.c_void_p), ("count_connectors", ctypes.c_int),
                        ("connectors", ctypes.POINTER(ctypes.c_uint32)), ("count_encoders", ctypes.c_int),
                        ("encoders", ctypes.c_void_p), ("min_w", ctypes.c_uint32), ("max_w", ctypes.c_uint32),
                        ("min_h", ctypes.c_uint32), ("max_h", ctypes.c_uint32)]

        class Conn(ctypes.Structure):
            _fields_ = [("connector_id", ctypes.c_uint32), ("encoder_id", ctypes.c_uint32),
                        ("connector_type", ctypes.c_uint32), ("connector_type_id", ctypes.c_uint32),
                        ("connection", ctypes.c_int), ("mmWidth", ctypes.c_uint32), ("mmHeight", ctypes.c_uint32),
                        ("subpixel", ctypes.c_int), ("count_modes", ctypes.c_int), ("modes", ctypes.c_void_p),
                        ("count_props", ctypes.c_int), ("props", ctypes.POINTER(ctypes.c_uint32)),
                        ("prop_values", ctypes.POINTER(ctypes.c_uint64)), ("count_encoders", ctypes.c_int),
                        ("encoders", ctypes.c_void_p)]

        class Prop(ctypes.Structure):
            _fields_ = [("prop_id", ctypes.c_uint32), ("flags", ctypes.c_uint32), ("name", ctypes.c_char * 32)]

        lib.drmModeGetResources.restype = ctypes.POINTER(Res)
        lib.drmModeGetConnector.restype = ctypes.POINTER(Conn)
        lib.drmModeGetProperty.restype = ctypes.POINTER(Prop)
        done = 0
        for fd in os.listdir("/proc/self/fd"):
            try:
                try:
                    if not os.readlink("/proc/self/fd/" + fd).startswith("/dev/dri/card"):
                        continue
                except OSError:
                    continue
                fdn = int(fd)
                res = lib.drmModeGetResources(fdn)
                if not res:
                    continue
                for k in range(res.contents.count_connectors):
                    cid = res.contents.connectors[k]
                    c = lib.drmModeGetConnector(fdn, cid)
                    if not c:
                        continue
                    if c.contents.connection == 1:                       # connected
                        for n in range(c.contents.count_props):
                            pr = lib.drmModeGetProperty(fdn, c.contents.props[n])
                            if pr and pr.contents.name == b"DPMS":
                                rc = lib.drmModeConnectorSetProperty(fdn, cid, pr.contents.prop_id,
                                                                     ctypes.c_uint64(0 if on else 3))
                                core.dlog("screen sleep: DPMS %s on connector %d fd %d -> %d" % ("on" if on else "off", cid, fdn, rc))
                                if rc == 0:
                                    done += 1
                            if pr:
                                lib.drmModeFreeProperty(pr)
                    lib.drmModeFreeConnector(c)
                lib.drmModeFreeResources(res)
            except Exception as ex:
                core.dlog("screen sleep: DPMS error %r" % ex)
        return done

    def screen_power(self, on):
        """Switch the monitor to standby (DPMS) or back on; a DSI backlight too if there is one."""
        try:
            n = self.drm_dpms(on)
        except Exception as ex:
            n = 0
            core.dlog("screen sleep: DPMS failed %r" % ex)
        if not n:
            core.dlog("screen sleep: DPMS not available - screen is just black")
        try:
            for bl in glob.glob("/sys/class/backlight/*/bl_power"):
                with open(bl, "w") as f:
                    f.write("0" if on else "1")
        except Exception:
            pass

    def sleep_check(self):
        """True while the screen is asleep (blank, not drawing). Called every loop."""
        if self.asleep:
            return True
        m = self.sleep_minutes()
        if m and time.time() - self.last_input > m * 60:
            self.asleep = True
            core.dlog("screen sleep: asleep after %d min with no input" % m)
            try:
                self.scr.fill((0, 0, 0))
                pygame.display.flip()
            except Exception:
                pass
            self.screen_power(False)
            return True
        return False

    def sleep_wake(self):
        self.asleep = False
        self.last_input = time.time()
        core.dlog("screen sleep: woke on input")
        self.screen_power(True)
        self.e.dirty = True
        self.last_draw = 0

    # -------------------------------------------------- Settings: an iOS-style grouped list
    def settings_rows(self):
        e = self.e
        rows = []
        sec = lambda t: rows.append(("sec", t))                                             # noqa: E731
        tog = lambda l, d, on, act, ok=True: rows.append(("tog", l, d, on, act, ok))        # noqa: E731
        ch = lambda l, d, v, act: rows.append(("ch", l, d, v, act, True))                   # noqa: E731
        go = lambda l, d, act: rows.append(("go", l, d, None, act, True))                   # noqa: E731
        off = core.offline_mode()
        snd = e.sound_on()
        sec("Appearance")
        ch("Theme", "Colours of the whole dashboard", THEME_NAMES[self.theme].split()[0], ("theme",))
        ch("Look", "Classic, glass or minimal", SKINS[CFG.get("skin", "classic").strip().lower() if CFG.get("skin", "classic").strip().lower() in SKINS else "classic"].split()[-1], ("skin",))
        ch("Layout", "How the Home tiles are arranged", LAYOUTS[self.layout_name()][0].split()[0], ("layout",))
        ch("Screen size", "Auto, 1080p, 720p or custom", core.App.SCREEN_LABELS.get(e.screen_mode(), "Auto"), ("scrres",))
        ch("Screen sleep", "Blank the screen after no input. Any key or mouse move wakes it", self.sleep_label(), ("scrsleep",))
        go("Performance", "Animations, blur and memory options", ("perf",))
        sec("Sound")
        tog("Sounds", "Chimes for new messages" + (" (no speaker found)" if self.sound.ok is False else ""), snd, ("sound",))
        sec("Messaging")
        tog("RF Blaster", "Floods every try, 4 sends, faster retries. More airtime.", e.blaster(), ("blaster",))
        ch("Auto advert", "Send a flood advert on a schedule", e.auto_advert_label(), ("autoadv",))
        tog("Reply to ping", "Answers a direct message containing the word ping with pong!", self.e.ping_reply_on(), ("pingreply",))
        tog("Message pop-up", "A preview at the bottom right when a message arrives", self.msg_popup_on(), ("msgpop",))
        tog("Outpost mode", "Listen only: starts on Outpost and blocks all transmitting", e.outpost(), ("outpost",))
        sec("Tracking")
        tog("Record node trails", "Save a node's position each time it moves 15 m or more (last 300 points each)", str(CFG.get("track_record", "off")).strip().lower() == "on", ("trkrec",))
        ch("Show trails", "On the map: off, the selected node, or all nodes", self.track_mode().capitalize(), ("trkshow",))
        go("Clear trails", "Delete every saved trail", ("trkclear",))
        sec("Radio privacy")
        con = bool(e.mc)
        ch("Share telemetry", "Who can ask this radio for battery and status" + ("" if con else "  (not connected)"),
           e.rparam("telemetry_mode_base"), ("rparam", "telemetry_mode_base"))
        ch("Share location in telemetry", "Who sees where this radio is", e.rparam("telemetry_mode_loc"), ("rparam", "telemetry_mode_loc"))
        ch("Share sensor readings", "Who sees temperature and other sensors", e.rparam("telemetry_mode_env"), ("rparam", "telemetry_mode_env"))
        tog("Location in adverts", "Put this radio's position in its adverts", e.rparam("adv_loc_policy") == "on", ("rparam", "adv_loc_policy"), con)
        tog("Double ACKs", "Send each acknowledgement twice (helps weak links)", e.rparam("multi_acks") == "on", ("rparam", "multi_acks"), con)
        sec("Auto-add contacts")
        for t in ("companion", "repeater", "room", "sensor"):
            tog(t.capitalize() + "s", "Add heard " + t + "s to contacts by themselves", e.autoadd_on(t), ("aa", t))
        ch("Only within", "Skip nodes that are further away than this", "any distance" if not e.autoadd_hops() else f"{e.autoadd_hops()} hops", ("aahops",))
        sec("Network")
        tog("Remote access", "Share this screen with a phone or browser" + ("  (needs offline mode off)" if off else ""),
            e.web_status()["on"], ("web",), not off)
        ron = str(CFG.get("remote_api", "off")).lower() in ("on", "yes", "true", "1")
        rm = getattr(e, "remote", None)
        tog("Phone app", "Lets the MeshHop phone app connect from anywhere (no web pages)" + ("  (needs offline mode off)" if off else ""),
            ron, ("remoteapi",), not off)
        if ron:
            go("Pair phone (QR)", "Shows a code for the MeshHop phone app to scan (valid 10 minutes)", ("remotepair",))
            go("Pair read-only (QR)", "Same, but the phone can only look: no sending or changes", ("remotepair", "read"))
            npd = len(rm.paired()) if rm else 0
            go("Forget paired phones", "%d paired. Each must pair again" % npd, ("remoteforget",))
        tog("Offline mode", "Stops updates, reports and online maps", off, ("offline",))
        tog("Auto-update", "Installs a new version after a 3 minute countdown", self.auto_update_on(), ("autoupd",), not off)
        go("Radio firmware", e.fw_line() + ". Tap to check now", ("fw",))
        tog("Check radio firmware", "Looks for new MeshCore firmware twice a day", e.fw_on(), ("fwon",), not off)
        go("Wi-Fi", "Pick a network or change the password", ("wifi",))
        sec("Diagnostics")
        tog("Extra logging", "Keeps a detailed log for bug reports", str(CFG.get("log_verbose", "on")).lower() != "off", ("verbose",))
        go("Processes", "What is using the Pi", ("top",))
        go("Back up settings", "Saves a dated copy. /restore brings one back", ("backup",))
        go("Command console", "Type MeshHop commands, see what they say", ("console", "cli"))
        sec("Help")
        go("Release notes", "What changed in each version", ("notes",))
        go("Report a problem", "Sends the logs to the maintainer", ("report",))
        go("Request a feature", "Tell the maintainer what you want", ("request",))
        sec("Advanced")
        go("Pi terminal", "A shell on this Pi. Needs a keyboard", ("console", "shell"))
        go("MeshHop Lite", "Switch to the light screen (for slow Pis)",
           ("confirm", "Switch to MeshHop Lite?", ("ui", "classic")))
        return rows

    def set_coll(self):
        """The Settings sections that are folded shut (remembered across restarts)."""
        if not hasattr(self, "_set_coll"):
            self._set_coll = {t for t in str(CFG.get("settings_collapsed", "")).split("|") if t}
        return self._set_coll

    def set_coll_save(self):
        core.save_override({"settings_collapsed": "|".join(sorted(self._set_coll))})

    def draw_settings(self):
        c = self.content_rect()
        S = self.S
        self.panel(c, CYAN)
        self.text("Settings", (c.x + S(24), c.y + S(16)), "title", TEXT)
        body = pygame.Rect(c.x + S(24), c.y + S(76), c.w - S(48), c.h - S(96))
        allrows = self.settings_rows()
        coll = self.set_coll()
        counts, cur_t = {}, None
        for r in allrows:                                   # how many settings each section holds
            if r[0] == "sec":
                cur_t = r[1]
                counts[cur_t] = 0
            elif cur_t is not None:
                counts[cur_t] += 1
        rows, cur_t = [], None
        for r in allrows:                                   # collapsed sections show only their heading
            if r[0] == "sec":
                cur_t = r[1]
                rows.append(r)
            elif cur_t not in coll:
                rows.append(r)
        secs = [r[1] for r in allrows if r[0] == "sec"]
        any_open = any(t not in coll for t in secs)
        self.button((c.right - S(24) - S(220), c.y + S(14), S(220), S(46)), "Collapse all" if any_open else "Expand all",
                    ("setall", "collapse" if any_open else "expand"), CYAN)
        rh, sh_, gap = S(82), S(54), S(8)
        total = sum(sh_ if r[0] == "sec" else rh + gap for r in rows)
        self.settings_max = max(0, total - body.h)
        self.set_scroll = max(0, min(getattr(self, "set_scroll", 0), self.settings_max))
        mp = self.mouse_pos()
        prev = self.scr.get_clip()
        self.scr.set_clip(body)
        y = body.y - self.set_scroll
        for r in rows:
            if r[0] == "sec":
                if body.y - sh_ < y < body.bottom:
                    hr = pygame.Rect(body.x, y + S(8), body.w - S(14), sh_ - S(12))
                    shut = r[1] in coll
                    if hr.collidepoint(mp) and body.collidepoint(mp):
                        pygame.draw.rect(self.scr, _mix(PANEL[:3], CYAN, 0.14), hr, border_radius=S(10))
                    ax, ay = hr.x + S(20), hr.centery
                    tri = [(ax - S(5), ay - S(8)), (ax - S(5), ay + S(8)), (ax + S(7), ay)] if shut else \
                          [(ax - S(8), ay - S(5)), (ax + S(8), ay - S(5)), (ax, ay + S(7))]
                    pygame.draw.polygon(self.scr, CYAN if shut else DIM, tri)
                    self.text(r[1].upper(), (hr.x + S(40), hr.centery), "tiny", DIM if shut else FAINT, "midleft")
                    self.text(f"{counts.get(r[1], 0)} settings" if shut else "", (hr.right - S(16), hr.centery),
                              "tiny", FAINT, "midright")
                    self.hits.append((hr.clip(body), ("setsec", r[1])))
                y += sh_
                continue
            kind, label, desc, val, act, ok = r
            rect = pygame.Rect(body.x, y, body.w - S(14), rh)
            y += rh + gap
            if rect.bottom < body.y or rect.y > body.bottom:
                continue
            hot = ok and rect.collidepoint(mp) and body.collidepoint(mp)
            pygame.draw.rect(self.scr, INK, rect, border_radius=S(14))
            if hot:
                hl = pygame.Surface(rect.size, pygame.SRCALPHA)
                pygame.draw.rect(hl, (*CYAN, 28), (0, 0, *rect.size), border_radius=S(14))
                self.scr.blit(hl, rect.topleft)
            rw = S(240) if kind == "ch" else S(110)
            self.text(label, (rect.x + S(24), rect.y + S(12)), "body", TEXT if ok else FAINT, maxw=rect.w - rw - S(48))
            if desc:
                self.text(desc, (rect.x + S(24), rect.y + S(48)), "tiny", DIM, maxw=rect.w - rw - S(48))
            if kind == "tog":
                sw = pygame.Rect(rect.right - S(24) - S(76), rect.centery - S(21), S(76), S(42))
                on = bool(val)
                pygame.draw.rect(self.scr, GREEN if (on and ok) else TILE_EDGE, sw, border_radius=S(21))
                kx = sw.right - S(21) if on else sw.x + S(21)
                pygame.draw.circle(self.scr, (245, 245, 245) if ok else DIM, (kx, sw.centery), S(17))
            else:
                if kind == "ch":
                    self.text(str(val), (rect.right - S(52), rect.centery), "small", CYAN, "midright")
                self.text("›", (rect.right - S(26), rect.centery), "bodyb", FAINT, "center")
            if ok:
                self.hits.append((rect.clip(body), act))
        self.scr.set_clip(prev)
        if self.settings_max:
            bar = pygame.Rect(c.right - S(18), body.y, S(6), body.h)
            pygame.draw.rect(self.scr, TILE_EDGE, bar, border_radius=S(3))
            th = max(S(40), int(body.h * body.h / (total or 1)))
            pygame.draw.rect(self.scr, CYAN, (bar.x, bar.y + int((body.h - th) * self.set_scroll / self.settings_max),
                                              bar.w, th), border_radius=S(3))

    def draw_nodes(self):
        c = self.content_rect()
        S = self.S
        self.panel(c, AMBER)
        cl = self.contact_list()
        tr = self.text(f"Nodes  ·  {len(cl)} known", (c.x + S(24), c.y + S(16)), "title", TEXT)
        n_on = sum(1 for ct in cl if ct.get("_on_radio"))
        self.text(f"{n_on} on the radio (holds {self.e.radio_capacity()})  ·  {len(cl) - n_on} on the Pi only",
                  (tr.right + S(24), c.y + S(8)), "tiny", FAINT)
        npend = len(self.e.pending)
        self.button((c.right - S(24) - S(300), c.y + S(14), S(300), S(50)), "My contact card", ("card",), MAGENTA)
        add = "+ Add contact" + (f"  ({npend} heard)" if npend else "")
        aw = max(S(320), self.f["bodyb"].width(add) + S(44))
        self.button((c.right - S(24) - S(300) - S(16) - aw, c.y + S(14), aw, S(50)), add, ("add_sheet",), GREEN)
        self.text("type to search  ·  ★ to favorite  ·  click a column to sort", (tr.right + S(24), c.y + S(34)),
                  "small", DIM, maxw=max(S(10), c.right - S(24) - S(340) - aw - tr.right - S(40)))
        types = {1: "companion", 2: "repeater", 3: "room", 4: "sensor"}
        e = self.e
        # --- search box + filter chips
        ty = c.y + S(78)
        sb = pygame.Rect(c.x + S(24), ty, S(470), S(50))
        pygame.draw.rect(self.scr, INK, sb, border_radius=S(12))
        focused = getattr(self, "node_focus", False)
        pygame.draw.rect(self.scr, CYAN if (self.node_q or focused) else (*CYAN, 90), sb,
                         max(2, S(3)) if focused else max(1, S(2)), border_radius=S(12))
        q = self.node_q
        blink = int(time.time() * 2) % 2 == 0
        pygame.draw.circle(self.scr, CYAN, (sb.x + S(26), sb.y + S(22)), S(9), max(1, S(2)))
        pygame.draw.line(self.scr, CYAN, (sb.x + S(33), sb.y + S(29)), (sb.x + S(40), sb.y + S(36)), max(2, S(3)))
        if q:
            qr = self.text(q, (sb.x + S(50), sb.y + S(10)), "body", TEXT, maxw=sb.w - S(110))
            if blink:
                pygame.draw.line(self.scr, CYAN, (qr.right + S(3), sb.y + S(11)), (qr.right + S(3), sb.bottom - S(11)),
                                 max(2, S(2)))
            xr = pygame.Rect(sb.right - S(48), sb.y + S(5), S(40), S(40))
            self.text("✕", xr.center, "bodyb", DIM, "center")
            self.hits.append((sb, ("nodes_focus",)))
            self.hits.append((xr, ("nodes_q", "")))
        else:
            self.text("Search name, nickname or key...", (sb.x + S(56), sb.y + S(12)), "body", FAINT, maxw=sb.w - S(66))
            if focused and blink:                                    # blinking cursor once clicked
                pygame.draw.line(self.scr, CYAN, (sb.x + S(50), sb.y + S(11)), (sb.x + S(50), sb.bottom - S(11)),
                                 max(2, S(2)))
            self.hits.append((sb, ("nodes_focus",)))
        self.type_rects.append(pygame.Rect(sb))
        counts = {"all": len(cl), "fav": sum(1 for ct in cl if e.is_fav(ct.get("public_key")))}
        for ct in cl:
            t = types.get(ct.get("type"), "?")
            counts[t] = counts.get(t, 0) + 1
        x = sb.right + S(18)
        for key, lab, col in (("all", "All", CYAN), ("fav", "★ Favorites", AMBER), ("companion", "Companions", CYAN),
                              ("repeater", "Repeaters", AMBER), ("room", "Rooms", MAGENTA), ("sensor", "Sensors", GREEN)):
            if key in ("room", "sensor") and not counts.get(key) and self.node_filter != key:
                continue
            txt = f"{lab}  {counts.get(key, 0)}"
            w = self.f["small"].width(txt) + S(36)
            if x + w > c.right - S(24):
                break
            chip = pygame.Rect(x, ty + S(4), w, S(42))
            on = self.node_filter == key
            if on:
                pygame.draw.rect(self.scr, tuple(int(v * 0.3) for v in col), chip, border_radius=S(21))
            pygame.draw.rect(self.scr, col if on else (*col, 110), chip, max(1, S(2)), border_radius=S(21))
            self.text(txt, chip.center, "small", TEXT if on else DIM, "center")
            self.hits.append((chip, ("nodes_filter", key)))
            x = chip.right + S(12)
        loc = self.e.self_loc
        rows = []
        ql = q.lower().strip()
        for ct in cl:
            pk = ct.get("public_key") or ""
            t = types.get(ct.get("type"), "?")
            fav = e.is_fav(pk)
            if self.node_filter == "fav" and not fav:
                continue
            if self.node_filter not in ("all", "fav") and t != self.node_filter:
                continue
            if ql and not all(w in " ".join((e.cname(ct), clean(ct.get("adv_name") or ""), pk[:12], t)).lower()
                              for w in ql.split()):
                continue
            pl = ct.get("out_path_len")
            d = None
            if loc and (ct.get("adv_lat") or ct.get("adv_lon")):
                d = self.dist_bearing(loc, (ct["adv_lat"], ct["adv_lon"]))[0] * 0.621371
            rows.append({"ct": ct, "fav": fav, "name": self.e.cname(ct), "type": t,
                         "where": "radio" if ct.get("_on_radio") else "Pi",
                         "route": self.e.route_text(ct), "hops": pl if isinstance(pl, int) and pl >= 0 else 99,
                         "heard": ct.get("last_advert") or 0, "dist": d,
                         "key": (ct.get("public_key") or "")[:8]})
        k, rev = self.nodes_sort
        sk = {"route": lambda r: r["hops"], "dist": lambda r: r["dist"] if r["dist"] is not None else 1e9,
              "heard": lambda r: r["heard"], "fav": lambda r: (r["fav"], r["heard"])}.get(k, lambda r: str(r[k]).lower())
        rows.sort(key=sk, reverse=rev)
        if k != "fav":
            rows.sort(key=lambda r: not r["fav"])          # favorites stay on top, in the chosen order
        hx = c.x + S(24)
        hy = c.y + S(148)
        tw = c.w - S(48)
        x = hx
        for key, lab, frac in self.COLS:
            w = tw * frac
            arrow = (" ▼" if rev else " ▲") if key == k else ""
            r = self.text(lab.upper() + arrow, (x, hy), "head", CYAN if key == k else AMBER)
            self.hits.append((pygame.Rect(x, hy - S(6), w, S(30)), ("sort", key)))
            x += w
        pygame.draw.line(self.scr, (*AMBER, 90), (hx, hy + S(30)), (hx + tw, hy + S(30)))
        area = pygame.Rect(hx, hy + S(38), tw, c.bottom - hy - S(52))
        rowh = S(46)
        self.nodes_max = max(0, len(rows) * rowh - area.h)
        self.nodes_scroll = max(0, min(self.nodes_scroll, self.nodes_max))
        clip = self.scr.get_clip()
        self.scr.set_clip(area)
        y = area.y - self.nodes_scroll
        now = time.time()
        for i, row in enumerate(rows):
            if y + rowh < area.y:
                y += rowh
                continue
            if y > area.bottom:
                break
            rr = pygame.Rect(hx - S(8), y, tw + S(16), rowh - S(4))
            if rr.collidepoint(self.mouse_pos()):
                hl = pygame.Surface(rr.size, pygame.SRCALPHA)
                pygame.draw.rect(hl, (*CYAN, 35), (0, 0, *rr.size), border_radius=S(10))
                self.scr.blit(hl, rr.topleft)
            x = hx
            fresh = now - row["heard"] < 3600
            vals = [("★" if row["fav"] else "☆", AMBER if row["fav"] else FAINT), (row["name"], TEXT if fresh else DIM),
                    (row["type"], AMBER if row["type"] == "repeater" else CYAN),
                    (row["route"], DIM), (self.e.ago(row["heard"]) if row["heard"] else "-", GREEN if fresh else DIM),
                    (f"{row['dist']:.1f} mi" if row["dist"] is not None else "-", DIM),
                    (row["where"], GREEN if row["where"] == "radio" else FAINT), (row["key"], FAINT)]
            for (key, lab, frac), (v, col) in zip(self.COLS, vals):
                w = tw * frac
                self.text(v, (x, y + S(8)), "mono" if key == "key" else ("bodyb" if key == "fav" else "small"), col,
                          maxw=w - S(14))
                x += w
            self.hits.append((rr, ("node", row["ct"])))
            self.hits.append((pygame.Rect(hx - S(8), y, tw * self.COLS[0][2] + S(8), rowh - S(4)),
                              ("fav", row["ct"])))
            y += rowh
        self.scr.set_clip(clip)
        if not rows:
            msg = ("No nodes heard yet - adverts appear here as the radio hears them." if not cl else
                   f"Nothing matches '{q}'" if q else
                   "No favorites yet - click the ☆ next to a node to add it" if self.node_filter == "fav" else
                   "No nodes of this type")
            self.text(msg, area.center, "body", DIM, "center")

    # -------------------------------------------------- MAP
    def map_init(self):
        if self.map_z is not None:
            return
        loc = self.e.self_loc
        pts = [(c["adv_lat"], c["adv_lon"]) for c in self.located()]
        force = os.environ.get("MESHDASH_MAPCENTER")  # "lat,lon,zoom" - for screenshots
        if force:
            lat, lon, z = (float(v) for v in force.split(","))
            center, z = (lat, lon), int(z)
        elif loc:
            center, z = loc, 11
        elif pts:
            center = (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts))
            z = 9
        else:
            center, z = (39.5, -98.35), 4
        self.map_z = z
        self.map_c = tile_xy(center[0], center[1], z)

    def map_zoom(self, dz, anchor=None):
        self.map_init()
        nz = max(2, min(17, self.map_z + dz))
        if nz == self.map_z:
            return
        c = self.content_rect()
        ax, ay = anchor or c.center
        rect = getattr(self, "map_rect", None)
        can = bool(dz in (1, -1) and rect and self.screen == "map" and not self.pick_loc
                   and self.pcfg("perf_zoomanim") != "off")
        snap = self.map_snapshot(rect, self.map_c, self.map_z) if can and dz > 0 else None   # zoom in: the old view
        tx = self.map_c[0] + (ax - c.centerx) / 256
        ty = self.map_c[1] + (ay - c.centery) / 256
        lat, lon = xy_latlon(tx, ty, self.map_z)
        nx, ny = tile_xy(lat, lon, nz)
        self.map_c = (nx - (ax - c.centerx) / 256, ny - (ay - c.centery) / 256)
        self.map_z = nz
        if can and dz < 0:
            snap = self.map_snapshot(rect, self.map_c, self.map_z)                           # zoom out: the new view
        if snap:
            self.zoomanim = {"surf": snap[0], "info": snap[1], "dir": dz, "t0": time.time(), "dur": 0.16,
                             "anchor": (min(max(ax, rect.x), rect.right), min(max(ay, rect.y), rect.bottom))}
            self.e.dirty = True

    def map_snapshot(self, rect, c, z):
        """The map content alone (no buttons) for the view centred on tile position c, as a picture."""
        surf = pygame.Surface(rect.size, 0, self.scr)
        saved = self.scr
        self.scr = surf
        try:
            info = self.map_content(pygame.Rect(0, 0, rect.w, rect.h), c[0] - rect.w / 2 / 256, c[1] - rect.h / 2 / 256,
                                    z, nocache=True, ref=pygame.Rect(0, 0, rect.w, rect.h))
        finally:
            self.scr = saved
        return surf, info

    def map_zoom_blit(self, inner, za, p):
        """One frame of the zoom: the picture scaled about the point that was zoomed on (ease-out)."""
        ease = p * (2 - p)
        sc = 2 ** (ease if za["dir"] > 0 else 1 - ease)
        w, h = int(inner.w * sc), int(inner.h * sc)
        ax, ay = za["anchor"]
        self.scr.blit(pygame.transform.scale(za["surf"], (w, h)),
                      (round(ax - (ax - inner.x) * sc), round(ay - (ay - inner.y) * sc)))

    def track_mode(self):
        m = str(CFG.get("track_show", "off")).strip().lower()
        return m if m in ("selected", "all") else "off"

    def draw_map(self):
        self.map_init()
        fk = getattr(self, "map_follow", None)
        if fk:
            ct = next((c for c in self.located() if (c.get("public_key") or "")[:12] == fk), None)
            if ct and self.map_z is not None and not self.drag:
                self.map_c = tile_xy(ct["adv_lat"], ct["adv_lon"], self.map_z)
        c = self.content_rect()
        S = self.S
        self.panel(c, GREEN, radius=S(18))
        inner = c.inflate(-S(6), -S(6))
        clip = self.scr.get_clip()
        self.scr.set_clip(inner)
        z = self.map_z
        cx, cy = self.map_c
        x0 = cx - inner.w / 2 / 256
        y0 = cy - inner.h / 2 / 256
        if not self.drag:
            self._bk = None
        za = getattr(self, "zoomanim", None)
        if za:
            p = (time.time() - za["t0"]) / za["dur"]
            if p >= 1:
                self.zoomanim = za = None
        if za:
            self.map_zoom_blit(inner, za, p)
            missing, used_vector = za["info"]
        elif self.drag and not self.pick_loc and self.map_drag_blit(inner, x0, y0, z):
            missing, used_vector = self._bk["info"]
        else:
            missing, used_vector = self.map_content(inner, x0, y0, z)
        self.scr.set_clip(clip)
        # overlay controls
        bx = c.right - S(80)
        self.button((bx, c.y + S(20), S(60), S(60)), "+", ("zoom", 1), CYAN, solid=True)
        self.button((bx, c.y + S(90), S(60), S(60)), "−", ("zoom", -1), CYAN, solid=True)
        self.button((bx, c.y + S(160), S(60), S(60)), "◎", ("center",), MAGENTA, solid=True)
        dl = self.downloads.active()
        lab = f"Maps {dl['pct']:.0f}%" if dl and dl.get("pct") is not None else "Offline maps"
        self.button((c.x + S(20), c.y + S(20), S(250), S(50)), lab, ("maps",), GREEN, solid=True)
        self.button((c.x + S(20), c.y + S(82), S(250), S(50)), "Cancel" if self.pick_loc else "Set my location",
                    ("pickloc",), MAGENTA, self.e.connected or self.pick_loc, solid=True)
        tm = self.track_mode()
        self.button((c.x + S(20), c.y + S(144), S(250), S(50)), "Trails: " + tm.capitalize(), ("trkshow",), AMBER, solid=True)
        sk = getattr(self, "map_sel", None)
        sct = next((x for x in self.located() if (x.get("public_key") or "")[:12] == sk), None) if sk else None
        if sct:
            fl = getattr(self, "map_follow", None) == sk
            self.button((c.x + S(20), c.y + S(206), S(250), S(50)), "Stop following" if fl else "Follow " + self.e.cname(sct)[:14],
                        ("follow",), CYAN, solid=True)
            self.pill("Selected: " + self.e.cname(sct) + "  ·  tap empty map to deselect", (c.centerx, c.bottom - S(100)), CYAN, anchor="midbottom")
        if self.pick_loc:
            self.pill("Click the map where this node is  ·  Esc cancels", (c.centerx, c.y + S(24)), MAGENTA,
                      font="small", anchor="midtop")
        lat, lon = xy_latlon(cx, cy, z)
        self.pill(f"zoom {z}   {lat:.4f}, {lon:.4f}", (c.x + S(20), c.bottom - S(20)), DIM, anchor="bottomleft")
        lx = c.x + S(20)                                  # legend: what each colour means (same as the web map)
        for lab, col in (("Companion", CYAN), ("Repeater", AMBER), ("Room", GREEN), ("You", MAGENTA)):
            self.dot(col, (lx + S(6), c.bottom - S(62)), S(6))
            self.text(lab, (lx + S(18), c.bottom - S(62)), "tiny", DIM, "midleft")
            lx += S(26) + self.f["tiny"].width(lab) + S(14)
        self.text(mapdata.ATTRIBUTION if used_vector else "© OpenStreetMap contributors",
                  (c.right - S(16), c.bottom - S(14)), "tiny", DIM, "bottomright")
        if missing and time.time() < self.tiles.offline_until and not self.pick_loc:
            self.pill("offline — download this area in Offline maps to see it without internet",
                      (c.centerx, c.y + S(24)), AMBER, anchor="midtop")
        if not self.located() and not self.e.self_loc:
            self.pill("Use “Set my location” (top left) so distances work",
                      (c.centerx, c.bottom - S(60)), AMBER, anchor="midbottom")
        self.map_rect = inner
        self.map_view = (inner, x0, y0, z)

    def draw_trace_line(self, to_px):
        """The last trace, drawn as a line through the repeaters it passed (green strong .. red weak)."""
        tr = getattr(self.e, "last_trace", None)
        if not tr or time.time() - tr["ts"] > 1800 or not self.e.self_loc:
            return
        cts = self.located()
        pts = [(to_px(*self.e.self_loc), None)]
        for i, h in enumerate(tr["hops"]):
            hit = [c for c in cts if c.get("public_key", "").lower().startswith(h.lower())]
            if len(hit) == 1:
                snr = tr["snr"][i] if i < len(tr["snr"]) else None
                pts.append((to_px(hit[0]["adv_lat"], hit[0]["adv_lon"]), snr))
        S = self.S
        for (a, _), (b, snr) in zip(pts, pts[1:]):
            col = GREEN if snr is None or snr >= 5 else AMBER if snr >= -5 else RED
            pygame.draw.line(self.scr, INK, a, b, max(5, S(6)))
            pygame.draw.line(self.scr, col, a, b, max(3, S(3)))

    def draw_tag_lines(self, tags):
        S = self.S
        for (px, py), (ax, ay), box, name, col in tags:              # leader lines under everything else
            if (ax, ay) != (px, py):
                pygame.draw.line(self.scr, INK, (px, py), (ax, ay), max(3, S(3)))
                pygame.draw.aaline(self.scr, tuple(int(v * 0.8) for v in col), (px, py), (ax, ay))

    def draw_tag_boxes(self, tags):
        S = self.S
        for (px, py), _, box, name, col in tags:                    # name tags, tied to their dot by colour
            pygame.draw.rect(self.scr, INK, box, border_radius=S(6))
            pygame.draw.rect(self.scr, tuple(int(v * 0.55) for v in col), box, 1, border_radius=S(6))
            self.text(name, (box.x + S(6), box.centery), "tiny", TEXT, "midleft", maxw=box.w - S(10))

    def map_tags_sliding(self, inner, x0, y0, z, shift=(0, 0)):
        """The last settled name-tag layout, moved to follow the map (used while dragging)."""
        tc = getattr(self, "_tagcache", None)
        if not tc or tc["z"] != z or z < 9 or self.pcfg("perf_tags") == "off":
            return []
        dx, dy = (tc["x0"] - x0) * 256 + shift[0], (tc["y0"] - y0) * 256 + shift[1]
        idx, idy = int(round(dx)), int(round(dy))
        tags = [((p[0] + dx, p[1] + dy), (a[0] + dx, a[1] + dy), box.move(idx, idy), name, col)
                for p, a, box, name, col in tc["tags"]]
        return [t for t in tags if inner.colliderect(t[2])]

    def map_content(self, inner, x0, y0, z, nocache=False, ref=None):
        """Tiles, place names, node dots and name tags for the view whose top-left is tile (x0, y0), onto self.scr."""
        S = self.S
        self.scr.set_clip(inner)
        missing = 0
        labels, used_vector = [], False
        if getattr(self, "raster_shade_col", None) != MAP_SHADE:
            self.raster_shade = pygame.Surface((256, 256), pygame.SRCALPHA)
            self.raster_shade.fill(MAP_SHADE)  # darken online map tiles to fit the theme
            self.raster_shade_col = MAP_SHADE
        for tx in range(int(math.floor(x0)), int(math.floor(x0 + inner.w / 256)) + 1):
            for ty in range(int(math.floor(y0)), int(math.floor(y0 + inner.h / 256)) + 1):
                if ty < 0 or ty >= 2 ** z:
                    continue
                px = inner.x + (tx - x0) * 256
                py = inner.y + (ty - y0) * 256
                v = self.tiles.vec(z, tx % (2 ** z), ty)
                if v:
                    self.scr.blit(v[0], (int(px), int(py)))
                    labels += [(n, px + lx, py + ly, k, rk) for n, lx, ly, k, rk in v[1]]
                    used_vector = True
                    continue
                surf = self.tiles.get(z, tx % (2 ** z), ty) if v is None else None
                if surf:
                    self.scr.blit(surf, (int(px), int(py)))
                    self.scr.blit(self.raster_shade, (int(px), int(py)))
                else:
                    missing += 1
                    pygame.draw.rect(self.scr, TILE_BLANK, (int(px), int(py), 256, 256))
                    pygame.draw.rect(self.scr, TILE_EDGE, (int(px), int(py), 256, 256), 1)
        place_boxes = self.draw_map_labels(labels, inner)

        def to_px(lat, lon):
            x, y = tile_xy(lat, lon, z)
            return inner.x + (x - x0) * 256, inner.y + (y - y0) * 256
        try:
            tm, sk = self.track_mode(), getattr(self, "map_sel", None)
            for k, pts in (self.e.track_all().items() if tm != "off" else ()):          # trails of nodes that have moved
                if tm == "selected" and k != sk:
                    continue
                xy = [to_px(la, lo) for la, lo in pts]
                if any(inner.inflate(S(200), S(200)).collidepoint(p) for p in xy):
                    pygame.draw.lines(self.scr, AMBER, False, [(int(x), int(y)) for x, y in xy], max(2, S(3)))
        except Exception as ex:
            dlog("map trail failed: %r" % (ex,))
        nodes = []
        self.map_hits = []
        for ct in self.located():
            px, py = to_px(ct["adv_lat"], ct["adv_lon"])
            self.map_hits.append((px, py, (ct.get("public_key") or "")[:12]))
            if inner.collidepoint(px, py):
                col = AMBER if ct.get("type") == 2 else (GREEN if ct.get("type") == 3 else CYAN)
                nodes.append((px, py, col, self.e.cname(ct)))
        tags = []
        if z >= 9 and self.pcfg("perf_tags") != "off" and nocache:
            tags = self.map_tags_sliding(inner, x0, y0, z, (inner.x - ref.x, inner.y - ref.y))   # the settled layout
        elif z >= 9 and self.pcfg("perf_tags") != "off":
            # Placing the name tags is the slow part on a Pi 3, so it's done once when the view settles; while
            # you pan, the last layout just slides along with the map (new nodes show as dots until it stops).
            now = time.time()
            view = (z, round(x0, 4), round(y0, 4))
            if view != getattr(self, "_map_lastview", None):
                self._map_lastview = view
                self._map_move_t = now
            moving = now - getattr(self, "_map_move_t", 0) < 0.35
            sig = (z, inner.size, len(nodes), hash(tuple(n[3] for n in nodes)), len(place_boxes))
            tc = getattr(self, "_tagcache", None)
            if tc and tc["z"] == z and moving:
                dx, dy = (tc["x0"] - x0) * 256, (tc["y0"] - y0) * 256
                idx, idy = int(round(dx)), int(round(dy))
                tags = [((p[0] + dx, p[1] + dy), (a[0] + dx, a[1] + dy), box.move(idx, idy), name, col)
                        for p, a, box, name, col in tc["tags"]]
                tags = [t for t in tags if inner.colliderect(t[2])]
            elif tc and tc["sig"] == sig and tc["x0"] == x0 and tc["y0"] == y0:
                tags = tc["tags"]
            elif not getattr(self, "_tags_later", False) and (not tc or tc["z"] != z) and len(nodes) > 40:
                self._tags_later = True                  # just zoomed: show the map now, lay the names out next frame
                self.e.dirty = True
            else:
                self._tags_later = False
                tags = self.place_node_labels(nodes, inner, place_boxes)
                self._tagcache = {"z": z, "sig": sig, "x0": x0, "y0": y0, "tags": tags}
        self.draw_tag_lines(tags)
        self.draw_trace_line(to_px)
        if z < 9 and len(nodes) > 1:
            # zoomed far out: nodes that would overlap are grouped into numbered circles (the web map does the same)
            cell, groups = S(36), {}
            for nd in nodes:
                groups.setdefault((int(nd[0] // cell), int(nd[1] // cell)), []).append(nd)
            singles = []
            for g in groups.values():
                if len(g) == 1:
                    singles.append(g[0])
                    continue
                gx, gy = sum(n[0] for n in g) / len(g), sum(n[1] for n in g) / len(g)
                r = S(13) if len(g) < 10 else S(16) if len(g) < 100 else S(19)
                self.dot((0, 0, 0), (gx, gy), r + S(2))
                self.dot(AMBER, (gx, gy), r)
                self.text(str(len(g)), (gx, gy), "tiny", INK, "center")
            nodes = singles
        _sk = getattr(self, "map_sel", None)
        for px, py, k_ in getattr(self, "map_hits", []):
            if _sk and k_ == _sk:
                self.dot(CYAN, (px, py), S(16), 3)
        for px, py, col, _ in nodes:
            self.dot((0, 0, 0), (px, py), S(9))
            self.dot(col, (px, py), S(7))
        self.draw_tag_boxes(tags)
        if self.e.self_loc:
            px, py = to_px(*self.e.self_loc)
            self.dot(MAGENTA, (px, py), S(11), 3)
            self.dot(MAGENTA, (px, py), S(4))
        return missing, used_vector

    def map_drag_blit(self, inner, x0, y0, z):
        """While dragging, draw the map once into an image a little bigger than the view and just slide it, instead of
        redrawing every tile, name and dot on each frame. Returns False when the normal drawing has to be used."""
        S = self.S
        m = S(320)
        key = (z, inner.size, MAP_SHADE, self.pcfg("perf_tags"), len(self.located()))
        bk = getattr(self, "_bk", None)
        if not bk or bk["key"] != key or (bk["info"][0] and time.time() - bk["t"] > 0.7) or abs((bk["x0"] - x0) * 256 + m) > m - 8 or abs((bk["y0"] - y0) * 256 + m) > m - 8:
            w, h = inner.w + 2 * m, inner.h + 2 * m
            surf = pygame.Surface((w, h), 0, self.scr)
            saved = self.scr
            self.scr = surf
            try:
                info = self.map_content(pygame.Rect(0, 0, w, h), x0 - m / 256, y0 - m / 256, z, nocache=True, ref=inner)
            finally:
                self.scr = saved
            bk = self._bk = {"key": key, "surf": surf, "x0": x0 - m / 256, "y0": y0 - m / 256, "info": info,
                                  "t": time.time()}      # tiles still arriving? it is redrawn every 0.7 s to show them
        self.scr.blit(bk["surf"], (inner.x + round((bk["x0"] - x0) * 256), inner.y + round((bk["y0"] - y0) * 256)))
        return True

    def draw_map_labels(self, labels, inner):
        S = self.S
        placed = []
        labels.sort(key=lambda l: l[4])
        for name, x, y, kind, rank in labels[:120]:
            if not inner.collidepoint(x, y):
                continue
            if kind in ("country", "region"):
                font, col, txt = ("bodyb" if kind == "country" else "small"), (150, 140, 200), name.upper()
            else:
                font = "body" if rank < 150 else ("small" if rank < 280 else "tiny")
                col, txt = (226, 222, 250), name
            surf = self.f[font].render(txt, col)
            r = surf.get_rect(center=(int(x), int(y)))
            box = r.inflate(S(14), S(6))
            if any(box.colliderect(p) for p in placed):
                continue
            placed.append(box)
            halo = self.f[font].render(txt, INK)
            for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                self.scr.blit(halo, r.move(dx, dy))
            self.scr.blit(surf, r)
        return placed

    def place_node_labels(self, nodes, inner, avoid=()):
        """Spread node names out so they don't pile up: each name goes in the nearest free spot around its
        dot (right next to it when there's room), with a leader line back to the dot when it had to move.
        Returns [((dot x, y), (line end x, y), box, name, colour)]."""
        S = self.S
        dots = [pygame.Rect(int(x) - S(10), int(y) - S(10), S(20), S(20)) for x, y, *_ in nodes]
        sizes = []
        for x, y, col, name in nodes:
            w = min(S(220), self.f["tiny"].width(name)) + S(14)
            sizes.append((w, self.f["tiny"].render("Ag", TEXT).get_height() + S(6)))
        # crowded dots choose first, so they get the closest spots
        near = S(70)
        cells = {}
        for i, nd in enumerate(nodes):
            cells.setdefault((int(nd[0] // near), int(nd[1] // near)), []).append(i)

        def crowd(i):
            x, y = nodes[i][0], nodes[i][1]
            gx, gy = int(x // near), int(y // near)
            return sum(1 for ax in (gx - 1, gx, gx + 1) for ay in (gy - 1, gy, gy + 1) for j in cells.get((ax, ay), ())
                       if abs(x - nodes[j][0]) < near and abs(y - nodes[j][1]) < near)
        order = sorted(range(len(nodes)), key=lambda i: -crowd(i))
        if len(order) > 250:                                 # very busy view: names for the 250 nearest the centre
            cxm, cym = inner.center
            keep = set(sorted(order, key=lambda i: (nodes[i][0] - cxm) ** 2 + (nodes[i][1] - cym) ** 2)[:250])
            order = [i for i in order if i in keep]
        radii = (S(12), S(34), S(60), S(90), S(125), S(165), S(210), S(260))
        angles = [math.radians(a) for a in (-35, 35, -145, 145, 0, 180, -70, 70, -110, 110, -90, 90, -15, 15, -165, 165)]
        bounds = inner.inflate(-S(8), -S(8))
        placed, avoid, out = [], list(avoid), []
        misses = 0
        # every spot to try, in order: (distance, x offset, y offset, how the tag hangs off it). Worked out once.
        spots = []
        for rad in radii:
            for a in angles:
                ca, sa = math.cos(a), math.sin(a)
                mode = (2 if sa < 0 else 3) if abs(sa) > 0.9 else (0 if ca >= -0.01 else 1)
                spots.append((rad, ca * rad, sa * rad, mode))
        px6, py4, near_r = S(6), S(4), S(12)
        for i in order:
            if len(out) >= 150 or misses >= 40:              # screen is full: stop hunting for room (slow on a Pi 3)
                break
            x, y, col, name = nodes[i]
            w, h = sizes[i]
            hw, hh = w // 2, h // 2
            best = fallback = None
            for rad, ox, oy, mode in spots:                  # first spot clear of town names too, else the first free one
                ix, iy = int(x + ox), int(y + oy)
                if mode == 0:                                # tag grows away from the dot
                    box = pygame.Rect(ix, iy - hh, w, h)
                elif mode == 1:
                    box = pygame.Rect(ix - w, iy - hh, w, h)
                elif mode == 2:                              # straight above/below: centred
                    box = pygame.Rect(ix - hw, iy - h, w, h)
                else:
                    box = pygame.Rect(ix - hw, iy, w, h)
                if not bounds.contains(box):
                    continue
                pad = box.inflate(px6, py4)
                if pad.collidelist(placed) >= 0 or pad.collidelist(dots) >= 0:
                    continue
                if pad.collidelist(avoid) < 0:
                    best = (rad, box, (x + ox, y + oy))
                    break
                if fallback is None:
                    fallback = (rad, box, (x + ox, y + oy))
            best = best or fallback
            if not best:
                misses += 1
                continue                                     # no room anywhere nearby: dot without a name
            misses = 0
            rad, box, (ex, ey) = best
            placed.append(box)
            end = (x, y) if rad <= near_r else (ex, ey)
            out.append(((x, y), end, box, name, col))
        return out

    def view_bbox(self):
        if not getattr(self, "map_view", None):
            return None
        inner, x0, y0, z = self.map_view
        n_lat, w_lon = xy_latlon(x0, y0, z)
        s_lat, e_lon = xy_latlon(x0 + inner.w / 256, y0 + inner.h / 256, z)
        return (w_lon, s_lat, e_lon, n_lat)

    # -------------------------------------------------- RADIO
    def draw_radio(self):
        def rx_err_rate(st):
            bad, good = st.get("recv_errors", 0) or 0, st.get("recv", 0) or 0
            return 100 * bad / (bad + good) if bad + good else 0

        def rx_err_text(st):
            bad = st.get("recv_errors", 0) or 0
            return f"{bad}   ({rx_err_rate(st):.1f}% of packets heard)" if bad else "0"

        cell = self.grid()
        e = self.e
        st = self.stats()
        di = e.dev_info or {}
        rc = getattr(e, "radio_cfg", {}) or {}
        info = (getattr(e.mc, "self_info", None) or {}) if e.mc else {}
        S = self.S

        def kv(r, rows, start=52, colx=200, reserve=0):
            # spread the rows over the panel: roomy when there's space, never past the bottom edge
            y = r.y + S(start)
            step = max(S(30), min(S(50), (r.bottom - S(16 + reserve) - y) // max(1, len(rows))))
            font = "body" if step >= S(36) else "small"
            for k, v, *col in rows:
                self.text(k, (r.x + S(22), y + S(3)), "small", FAINT)
                self.text(v, (r.x + S(colx), y), font, col[0] if col else TEXT, maxw=r.w - S(colx + 20))
                y += step

        r = self.panel(cell(0, 0, 2), PURPLE)
        self.tile_head(r, "Configuration", PURPLE)
        self.button((r.right - S(190), r.y + S(10), S(170), S(44)), "Edit", ("settings",), PURPLE, e.connected)
        lat, lon = info.get("adv_lat") or 0, info.get("adv_lon") or 0
        kv(r, [("Name", e.node_name),
               ("Board", " · ".join(x for x in (di.get("model"), di.get("ver")) if x) or "-"),
               ("Radio", f"{rc.get('freq') or info.get('radio_freq') or 0:.3f} MHz  ·  BW {info.get('radio_bw', '?')}"
                         f"  ·  SF{info.get('radio_sf', '?')}  ·  CR{info.get('radio_cr', '?')}"),
               ("TX power", f"{info.get('tx_power', '?')} dBm  (max {info.get('max_tx_power', '?')})"),
               ("Routing", f"{rc.get('path_hash', '?')}-byte path hash  ·  "
                           f"{'double' if rc.get('multi_acks') else 'single'} ACKs" +
                           (f"  ·  scope {core.CFG.get('flood_scope')}" if core.CFG.get('flood_scope') else "")),
               ("Contacts", "pick new nodes yourself" if e.settings_now()["manual_add"] else "auto-add new nodes"),
               ("Location", (f"{lat:.4f}, {lon:.4f}" + ("  ·  shared" if info.get("adv_loc_policy") else
                                                         "  ·  not shared")) if (lat or lon) else "not set")],
           start=60, colx=170)
        r = self.panel(cell(2, 0, 2), CYAN)
        self.tile_head(r, "Device", CYAN)
        kv(r, [("Model", di.get("model", "-")), ("Firmware", f"{di.get('ver', '-')}"),
               ("Built", di.get("fw_build", "-")), ("Uptime", e.dur(st.get("uptime_secs", 0))),
               ("Power", (lambda h, w: "USB only, no battery" if h is False else
                          (f"battery {self.batt_mv() / 1000:.2f} V" if self.batt_mv() else "-"))(*e.battery_state())),
               ("Contacts", f"{len(e.radio_contacts())} on radio / {e.radio_capacity()}  ·  {len(e.all_contacts())} total"
                            + (f"  ·  {len(e.pending)} waiting" if e.pending else ""))])
        r = self.panel(cell(0, 1, 2), MAGENTA)
        self.tile_head(r, "Signal & airtime", MAGENTA)
        nf = st.get("noise_floor")
        up = st.get("uptime_secs") or 0
        duty = 100 * (st.get("tx_air_secs") or 0) / up if up else 0
        kv(r, [("Noise floor", f"{nf} dBm" if nf is not None else "-", GREEN if nf is not None and nf <= -105 else AMBER),
               ("Last packet", f"{st.get('last_rssi', '-')} dBm  ·  SNR {st.get('last_snr', 0):+.1f}"),
               ("TX airtime", f"{e.dur(st.get('tx_air_secs', 0))}  ({duty:.1f}% duty)"),
               ("RX airtime", e.dur(st.get("rx_air_secs", 0)))])
        r = self.panel(cell(2, 1, 2), GREEN)
        self.tile_head(r, "Packets", GREEN)
        notes = self.wrap("RX errors: packets the radio heard but couldn't decode - garbled by interference, two "
                          "nodes talking at once, or a signal too weak. A few % is normal on a busy mesh.",
                          "tiny", r.w - S(44)) + \
            self.wrap("FW errors: problems inside the radio's own software, e.g. its send queue was full. "
                      "Should stay at 0 - if it keeps rising, restart the radio.", "tiny", r.w - S(44))
        kv(r, [("Received", f"{st.get('recv', 0)}   (flood {st.get('flood_rx', 0)}, direct {st.get('direct_rx', 0)})"),
               ("Sent", f"{st.get('sent', 0)}   (flood {st.get('flood_tx', 0)}, direct {st.get('direct_tx', 0)})"),
               ("RX errors", rx_err_text(st), AMBER if rx_err_rate(st) > 5 else TEXT),
               ("FW errors", str(st.get("errors", 0)), AMBER if st.get("errors") else TEXT)],
           reserve=len(notes) * 22 + 8)
        y = r.bottom - S(16) - S(22) * len(notes)
        for ln in notes:
            self.text(ln, (r.x + S(22), y), "tiny", DIM)
            y += S(22)
        r = self.panel(cell(0, 2, 4), AMBER)
        self.tile_head(r, "Actions", AMBER)
        wait = core.ADVERT_COOLDOWN - (time.monotonic() - e.last_advert)
        bw, bh = (r.w - S(48) - 7 * S(20)) // 8, S(70)
        y = r.y + S(60)
        x = r.x + S(24)
        self.button((x, y, bw, bh), "Node settings", ("settings",), PURPLE, e.connected)
        x += bw + S(20)
        self.button((x, y, bw, bh), "Send advert" if wait <= 0 else f"Advert in {int(wait) + 1}s",
                    ("advert",), AMBER, wait <= 0 and e.connected)
        x += bw + S(20)
        self.button((x, y, bw, bh), "Zero-hop advert" if wait <= 0 else f"Advert in {int(wait) + 1}s",
                    ("advert0",), AMBER, wait <= 0 and e.connected)
        x += bw + S(20)
        self.button((x, y, bw, bh), "My contact card", ("card",), MAGENTA, e.connected)
        x += bw + S(20)
        self.button((x, y, bw, bh), "Reload contacts", ("reload",), CYAN, e.connected)
        x += bw + S(20)
        self.button((x, y, bw, bh), "Packet monitor", ("packets",), BLUE)
        x += bw + S(20)
        self.button((x, y, bw, bh), "Node backup...", ("nodebk",), CYAN)
        x += bw + S(20)
        self.button((x, y, min(bw, r.right - S(24) - x), bh), "Change radio...", ("swap",), GREEN)
        self.text("Swapping radios (e.g. Heltec to RAK)? Press Change radio... BEFORE unplugging the old one - "
                  "it walks you through keeping your identity, contacts and channels.",
                  (r.x + S(24), y + bh + S(20)), "small", GREEN, maxw=r.w - S(48))
        self.text("Name, TX power, location and contact adding are stored on the radio. Region, path hash and ACKs "
                  "are also re-applied each time it connects.", (r.x + S(24), y + bh + S(52)), "small", DIM,
                  maxw=r.w - S(48))

    # -------------------------------------------------- SYSTEM
    def draw_system(self):
        cell = self.grid()
        pi = self.e.pi or {}
        S = self.S
        r = self.panel(cell(0, 0, 2, 2), BLUE)
        self.tile_head(r, "This Pi", BLUE)
        self.button((r.right - S(190), r.y + S(8), S(168), S(46)), "Wi-Fi", ("wifi",), CYAN)
        self.button((r.right - S(190) - S(228), r.y + S(8), S(214), S(46)), "Processes", ("top",), AMBER)
        rows = ([("Model", pi["model"], TEXT)] if pi.get("model") else []) + self.pi_rows(pi) + [
                ("Clock", "NTP synced" if pi.get("ntp") else "not synced", TEXT if pi.get("ntp") else AMBER),
                ("Radio port", (self.e.port or "-").replace("/dev/serial/by-id/", ""), TEXT),
                ("Remote access", (lambda w: w["urls"][0] if w["on"] else "off (offline mode)" if w.get("offline")
                                else "off")(self.e.web_status()), AMBER if core.offline_mode() else TEXT),
                ("Data folder", DATA_DIR, TEXT)]
        cpus = pi.get("cpus") or []
        if cpus:                                              # CPU as one coloured bar per core, then the temperature
            i = next((n for n, x in enumerate(rows) if x[0] == "CPU cores"), None)
            if i is not None:
                t = pi.get("temp")
                extra = "  ·  ".join(x for x in (f"{t:.0f}°C" if t is not None else "",
                                                 f"load {pi['load']:.2f} ({pi.get('cores', 1)} cores)" if pi.get("load") is not None else "") if x)
                rows[i:i + 1] = [("CPU cores", "__bars__", TEXT), ("Temp  ·  load", extra or "-", rows[i][2])]
        y = r.y + S(76)
        step = max(S(28), min(S(44), (r.bottom - S(12) - y) // len(rows)))
        font = "body" if step >= S(38) else "small"
        for k, v, col in rows:
            self.text(k, (r.x + S(22), y + S(3)), "small", FAINT)
            if v == "__bars__":
                avail = r.w - S(220)
                seg = avail // len(cpus)
                for n, c in enumerate(cpus):
                    bc = GREEN if c < 50 else AMBER if c < 80 else RED
                    x0 = r.x + S(200) + n * seg
                    self.text(f"C{n + 1}", (x0, y + S(3)), "tiny", FAINT)
                    bar = pygame.Rect(x0 + S(32), y + S(6), max(S(20), seg - S(120)), S(14))
                    pygame.draw.rect(self.scr, tuple(int(q * 0.28) for q in bc), bar, border_radius=S(7))
                    if c >= 1:
                        fw = bar.copy()
                        fw.w = max(S(14), int(bar.w * min(c, 100) / 100))
                        pygame.draw.rect(self.scr, bc, fw, border_radius=S(7))
                    self.text(f"{c:.0f}%", (bar.right + S(8), y + S(3)), "tiny", bc)
            else:
                self.text(v, (r.x + S(200), y), font, col, maxw=r.w - S(220))
            y += step
        r = self.panel(cell(2, 0, 2, 2), PURPLE)
        up = self.e.update
        st = up.get("state")
        self.tile_head(r, "Software", PURPLE, "F1–F6 screens  ·  /help for keys & commands")
        self.text(f"MeshHop {core.installed_version()}", (r.x + S(22), r.y + S(56)), "big", TEXT)
        self.button((r.right - S(230), r.y + S(58), S(208), S(52)), "Release notes", ("notes",), PURPLE)
        col = {"available": MAGENTA, "error": RED, "current": GREEN, "installing": AMBER,
               "restarting": AMBER, "checking": CYAN}.get(st, DIM)
        msg = up.get("msg") or "Updates are checked every 10 minutes when the Pi is online."
        y = r.y + S(126)
        for line in self.wrap(msg, "body", r.w - S(44))[:2]:
            self.text(line, (r.x + S(22), y), "body", col)
            y += S(34)
        if st == "available" and (up.get("changes") or up.get("notes")):
            ch = up.get("changes") or []
            news = ("What's new: " + "   ".join(f"{c['version']}: " + (" ".join(c['notes']) if isinstance(c.get('notes'), list) else str(c.get('notes', ''))) for c in ch)) if ch \
                else "What's new: " + up["notes"]
            for line in self.wrap(news, "small", r.w - S(44))[:3]:
                self.text(line, (r.x + S(22), y), "small", DIM)
                y += S(28)
            if len(ch) > 1 or any(c.get("details") for c in ch):
                self.text(f"{len(ch)} version{'s' if len(ch) != 1 else ''} since yours - see Release notes for every change",
                          (r.x + S(22), y), "small", CYAN, maxw=r.w - S(44))
                y += S(28)
        if up.get("checked"):
            self.text(f"last checked {self.e.ago(up['checked'])}", (r.x + S(22), r.bottom - S(196)), "tiny", FAINT)
        busy = st in ("checking", "installing", "restarting")
        bw = (r.w - S(44) - S(16)) // 2
        by = r.bottom - S(164)
        if st == "available":
            self.button((r.x + S(22), by, bw, S(66)), f"Install {up.get('latest')}",
                        ("confirm", f"Install MeshHop {up.get('latest')}? It restarts afterwards.",
                         ("update", "install")), MAGENTA, not busy)
        else:
            self.button((r.x + S(22), by, bw, S(66)), "Check now", ("update", "check"), CYAN, not busy)
        self.button((r.x + S(22) + bw + S(16), by, bw, S(66)), "Update from USB",
                    ("confirm", "Install the update file from the USB stick?", ("update", "usb")), BLUE, not busy)
        self.button((r.x + S(22), by + S(80), bw * 2 + S(16), S(56)), "Undo last update",
                    ("confirm", "Go back to the version before the last update?", ("update", "rollback")), DIM,
                    not busy and os.path.isdir("/opt/meshhop/prev"))
        r = self.panel(cell(0, 2, 4), AMBER)
        self.tile_head(r, "Interface & power", AMBER)
        bw, bh = S(320), S(72)
        y = r.y + S(64)
        x = r.x + S(24)
        self.button((x, y, bw, bh), "MeshHop Lite", ("confirm", "Switch to MeshHop Lite?",
                                                               ("ui", "classic")), CYAN)
        x += bw + S(20)
        self.button((x, y, S(220), bh), "Reboot", ("confirm", "Reboot the Pi?", ("power", "reboot")), AMBER)
        x += S(240)
        self.button((x, y, S(220), bh), "Shut down", ("confirm", "Shut down the Pi?", ("power", "poweroff")), RED)
        x += S(240)
        self.button((x, y, S(260), bh), "Exit to shell", ("confirm", "Exit to a login shell?", ("power", "shell")),
                    DIM)
        x += S(280)
        x, y = r.x + S(24), y + bh + S(18)
        self.button((x, y, bw, bh), "Settings", ("screen", "settings"), PURPLE)
        self.button((x + bw + S(20), y, bw, bh), "Report a problem", ("report",), MAGENTA)
        self.button((x + 2 * (bw + S(20)), y, bw, bh), "Request a feature", ("request",), CYAN)
        if core.LAUNCHER:
            # own slot: fourth in this row when it fits, else a row of its own (never on top of another button)
            lx, ly = x + 3 * (bw + S(20)), y
            if lx + bw > r.right - S(24):
                lx, ly = x, y + bh + S(18)
            self.button((lx, ly, bw, bh), "Quit to launcher",
                        ("confirm", "Quit to the launcher menu?", ("power", "quit")), CYAN)
            y = ly
        self.text("Sound, theme, layout, remote access and every other option now live under Settings.",
                  (x, y + bh + S(14)), "small", DIM, maxw=r.w - S(48))

    # -------------------------------------------------- sheets (settings form, node details, add contact, card)
    def open_settings(self):
        e = self.e
        if not e.connected:
            return e.set_status("Connect the radio first to change its settings")
        s = e.settings_now()
        usa = core.RADIO_PRESETS["usa"]
        is_usa = all(s[k] is not None and abs(float(s[k]) - u) < 0.0005
                     for k, u in zip(("freq", "bw", "sf", "cr"), usa))
        bw_choices = [(b, f"{b:g} kHz") for b in core.BANDWIDTHS]
        if s["bw"] is not None and not any(abs(b - float(s["bw"])) < 0.01 for b in core.BANDWIDTHS):
            bw_choices.append((float(s["bw"]), f"{float(s['bw']):g} kHz"))
        mx = s["max_tx_power"] or 22
        F = lambda key, label, typ, value, **kw: dict(key=key, label=label, type=typ, value=value, **kw)  # noqa: E731
        self.sheet = {
            "kind": "form", "title": "Node settings", "focus": None, "msg": "", "busy": False, "size": (1240, 1000),
            "save": self.save_settings, "orig": s,
            "fields": [
                F("name", "Node name", "text", s["name"], maxlen=31, hint="shown to everyone on the mesh"),
                F("preset", "Region preset", "choice", "usa" if is_usa else "custom",
                  choices=[("usa", "USA / Canada"), ("custom", "Custom")]),
                F("freq", "Frequency (MHz)", "text", f"{float(s['freq'] or usa[0]):.3f}", maxlen=10, radio=True),
                F("bw", "Bandwidth", "choice", float(s["bw"] or usa[1]), choices=bw_choices, radio=True),
                F("sf", "Spreading factor", "choice", int(s["sf"] or usa[2]),
                  choices=[(i, f"SF{i}") for i in range(5, 13)], radio=True),
                F("cr", "Coding rate", "choice", int(s["cr"] or usa[3]),
                  choices=[(i, f"4/{i}") for i in range(5, 9)], radio=True),
                F("tx_power", f"TX power (dBm, max {mx})", "text", str(s["tx_power"] or ""), maxlen=3),
                F("multi_acks", "Direct-message ACKs", "choice", bool(s["multi_acks"]),
                  choices=[(True, "Double (more reliable)"), (False, "Single")]),
                F("lat", "Latitude", "text", f"{s['lat']:.6f}" if s["lat"] else "", maxlen=12,
                  hint="decimal, e.g. 37.774900"),
                F("lon", "Longitude", "text", f"{s['lon']:.6f}" if s["lon"] else "", maxlen=12,
                  hint="decimal, e.g. -122.419400"),
                F("share_loc", "Location in adverts", "choice", bool(s["share_loc"]),
                  choices=[(True, "Shared"), (False, "Not shared")]),
                F("manual_add", "New nodes heard", "choice", bool(s["manual_add"]),
                  choices=[(False, "Add automatically"), (True, "I choose (Nodes > Add)")]),
                F("scope", "Flood scope (region)", "text", s.get("scope", ""), maxlen=30,
                  hint="e.g. #washington - only repeaters in that region pass your messages on. Blank = everywhere"),
                F("path_hash", "Path hash size", "choice", int(s["path_hash"] or 2),
                  choices=[(1, "1 byte"), (2, "2 bytes"), (3, "3 bytes")]),
                F("battery", "Radio battery", "choice", s["battery"] if s["battery"] in ("auto", "none", "yes")
                  else "auto", choices=[("auto", "Detect automatically"), ("none", "None - USB power only"),
                                        ("yes", "Battery fitted")]),
            ],
        }
        self.e.dirty = True

    @staticmethod
    def clean_scope(s):
        s = "".join(ch for ch in (s or "").strip().lower() if ch.isalnum() or ch in "-_#")
        return ("#" + s.lstrip("#")) if s.strip("#") else ""

    def open_blsheet(self, msg=""):
        """Flash the radio's bootloader (nRF52 radios: RAK4631, Seeed XIAO nRF52840)."""
        e = self.e
        fl, ports, port, boards, board = self.fl_state()
        g = e.bl_guess(port["label"]) if port else None
        F = lambda key, label, typ, value, **kw: dict(key=key, label=label, type=typ, value=value, **kw)  # noqa: E731
        saved = [e.fw_saved(e.bl_job(b)) for b in e.BL_BOARDS]
        ch = [(i, b["label"] + f"  -  {b['version']}" + ("   (saved on the Pi)" if saved[i] else "")) for i, b in enumerate(e.BL_BOARDS)]
        self.sheet = {
            "kind": "form", "title": "Bootloader flash", "focus": None, "msg": msg, "busy": False, "size": (1240, 860),
            "save": self.save_blsheet, "accent": RED, "save_label": "Flash bootloader",
            "sub": f"Radio: {port['label'][:60] if port else 'none plugged in'}",
            "fields": [F("board", "Board (must match the radio)", "choice", g if g is not None else 0, choices=ch, pos=(0, 0))],
            "note": ["", "", "Writes the stock bootloader for that board; the file's size and checksum are verified.",
                     "Use it to update an old bootloader, or to flash it again if it is damaged.",
                     ("RAK4631, RAK3401 1W (OTA-fix) or XIAO nRF52840 - pick the one that matches.", AMBER),
                     ("EXPERIMENTAL for the RAK3401 1W: one radio stopped responding after this. Test on a spare first.", RED),
                     ("A wrong or interrupted bootloader can leave a radio dead until a hardware programmer fixes it.", RED),
                     "Try a spare radio first. Keep it plugged in and don't unplug it while it runs.",
                     "Firmware, contacts and identity are normally kept. If it won't start MeshCore, flash the firmware again."]
                    + ([] if g is not None else [("MeshHop couldn't tell which board this is - check the Board field.", AMBER)]),
            "extra": ("Download to Pi", ("blsave",), PURPLE),
        }
        e.dirty = True

    def save_blsheet(self):
        sh = self.sheet
        e = self.e
        v = self.form_values()
        fl, ports, port, boards, board = self.fl_state()
        if not port:
            sh["msg"] = "Plug the radio in first, then pick it on the Flasher page"
            return
        b = e.BL_BOARDS[int(v["board"])]
        own = " MeshHop will disconnect from it and reconnect afterwards." if port["mine"] else ""
        self.sheet = None
        self.modal = ("confirm", f"Flash the {b['label']} bootloader onto {port['label'][:36]}? Do NOT unplug it.{own}",
                      ("blgo", int(v["board"])))

    def open_nodebk(self, msg=""):
        """Back up / restore the node list (keys), favorites and nicknames."""
        e = self.e
        fl = e.list_node_backups()
        F = lambda key, label, typ, value, **kw: dict(key=key, label=label, type=typ, value=value, **kw)  # noqa: E731
        ch = [(f[0], f"{time.strftime('%b %d  %H:%M', time.localtime(f[1]))}  -  {f[2]} nodes, {f[3]} favorites") for f in fl[:10]]
        self.sheet = {
            "kind": "form", "title": "Node backup", "focus": None, "msg": msg, "busy": False, "size": (1240, 620),
            "save": self.save_nodebk, "accent": CYAN, "save_label": "Restore selected",
            "sub": "Every node and key, favorites and nicknames. Restoring only adds. A daily backup is automatic.",
            "fields": [F("which", "Restore from", "choice", ch[0][0] if ch else "", choices=ch or [("", "No backups yet")], pos=(0, 0))],
            "extra": ("Back up now", ("nodebk", "now"), GREEN),
        }
        e.dirty = True

    def save_nodebk(self):
        sh = self.sheet
        v = self.form_values()
        if not v.get("which"):
            sh["msg"] = "No backup to restore yet - press Back up now"
            return
        sh["msg"] = self.e.restore_nodes(v["which"])

    def open_web(self):
        st = self.e.web_status()
        F = lambda key, label, typ, value, **kw: dict(key=key, label=label, type=typ, value=value, **kw)  # noqa: E731
        self.sheet = {
            "kind": "form", "title": "Remote access", "focus": None, "msg": "", "busy": False,
            "save": self.save_web, "size": (1240, 760), "accent": CYAN,
            "sub": "Read and send messages, see nodes and change settings from a phone or computer on the same network.",
            "fields": [
                F("enabled", "Remote access", "choice", st["enabled"], choices=[(False, "Off"), (True, "On")], pos=(0, 0)),
                F("port", "Port", "text", str(st["port"]), maxlen=5, pos=(1, 0)),
                F("password", "New password" if st["has_pass"] else "Password (needed to turn it on)", "text", "",
                  maxlen=64, secret=True, pos=(0, 1),
                  hint="leave empty to keep the current one" if st["has_pass"] else "at least 6 characters"),
            ],
            "note": self.web_note(st),
            "extra": ("Away from home...", ("away", "open"), MAGENTA),
        }
        self.e.dirty = True

    # -------------------------------------------------- change radio (keep identity)
    SWAP_STEPS = [
        ("With your OLD radio still plugged in, press Back up this radio below.",
         "MeshHop copies its identity key, contacts, channels and settings onto the Pi."),
        ("Leave 'Give the old radio a new identity' ticked (recommended).",
         "Straight after the backup the old radio gets a new random key and is renamed 'Spare XXXX', so it can "
         "never be mistaken for you if it's switched on again."),
        ("Unplug the old radio, then plug in the new one.",
         "Any MeshCore radio with Companion USB firmware works - Heltec, RAK4631 / WisMesh, Seeed, LilyGO..."),
        ("MeshHop notices the new radio and opens this screen again. Press Move my identity.",
         "Your key goes onto the new radio, followed by your contacts, channels and settings. It takes about a minute."),
        ("Send an advert (Radio screen). That's it.",
         "Everyone who has you as a contact keeps reaching you, with no need to re-add anything."),
    ]

    DOOM = [
        "The cables have been cut. The cloud can no longer find you. Somewhere in a data centre, a server "
        "sheds a single tear.",
        "When the power grid flickers, the cell towers fall silent and the last influencer posts their final "
        "unboxing video, you will still be here, sending messages over the airwaves like the ancients intended.",
        "No updates will come. No reports will leave. The maps you downloaded will remain, a faded record of the "
        "old world.",
        "Do not be afraid. Everything is fine. Everything will now be fine. Probably. Check the canned beans.",
    ]

    BACK = [
        "The cables have been reconnected. Somewhere, a server in a data centre wakes up, stretches, and says "
        "\u201cOh, there you are.\u201d",
        "Forty-seven thousand notifications are queueing up to greet you. A cat video has been waiting patiently "
        "since you left. Updates are pouring in like the tide.",
        "Wi-Fi is waking up and looking for your network. You may now argue with strangers online, order a "
        "pizza from a screen, and ask a search engine questions you could have answered yourself.",
        "Your inbox has multiplied in your absence. Somebody has been wrong on the internet this whole time, and "
        "only you can fix it. Group chats have developed lore you will never understand.",
        "Smart fridges are gossiping about you again. A software update the size of a small moon is quietly "
        "downloading itself. Your password manager would like a word.",
        "The tinfoil hat may be hung back on its hook, the emergency radio returned to the shelf, and the "
        "survival speech retired until next time.",
        "The canned beans may be returned to the cupboard. Civilisation has resumed. Please enjoy it responsibly.",
    ]

    def draw_sheet_back(self, sh):
        S = self.S
        r = self.sheet_frame(1180, 960, GREEN, "\u2600  BACK ON THE GRID  \u2600", "MeshHop has rejoined the internet.")
        y = r.y + S(120)
        for para in self.BACK:
            for ln in self.wrap(para, "body", r.w - S(80)):
                self.text(ln, (r.x + S(40), y), "body", TEXT)
                y += S(36)
            y += S(16)
        self.text("(The mesh never noticed the difference. Wi-Fi can take up to a minute to reconnect.)",
                  (r.x + S(40), r.bottom - S(150)), "small", DIM, maxw=r.w - S(80))
        self.button((r.centerx - S(260), r.bottom - S(104), S(520), S(70)), "Take me back to civilisation",
                    ("doom_ok",), GREEN)

    def draw_sheet_doom(self, sh):
        S = self.S
        r = self.sheet_frame(1180, 780, AMBER, "☢  OFFLINE MODE ENGAGED  ☢", "MeshHop is now off the grid.")
        y = r.y + S(120)
        for para in self.DOOM:
            for ln in self.wrap(para, "body", r.w - S(80)):
                self.text(ln, (r.x + S(40), y), "body", TEXT)
                y += S(36)
            y += S(16)
        self.text("(The mesh keeps working - it never needed the internet. Turn this off on the System screen.)",
                  (r.x + S(40), r.bottom - S(150)), "small", DIM, maxw=r.w - S(80))
        self.button((r.centerx - S(260), r.bottom - S(104), S(520), S(70)), "I am ready for the end times",
                    ("doom_ok",), AMBER)

    HIDE = [
        "The MeshHop is now sitting very still in the bushes, quietly observing nodes in their natural habitat.",
        "Here we see a repeater, relaying its daily packets with quiet dignity. Over there, a lone end node adverts "
        "into the wind, unaware that it is being watched.",
        "Please do not feed, advert or message the wildlife. Nothing will be transmitted from this Pi until the hide "
        "is packed up.",
    ]

    HIDE_OFF = [
        "The hide has been packed up, the binoculars are back in their case, and the MeshHop has emerged from "
        "the bushes with leaves in its antenna.",
        "The wildlife has been informed that it is no longer being watched, and has resumed advertising with "
        "renewed confidence. Transmitting is back.",
        "Nobody saw a thing. Nobody will believe it either.",
    ]

    def draw_sheet_hide_off(self, sh):
        S = self.S
        r = self.sheet_frame(1180, 700, CYAN, "\u2726  HIDE PACKED UP  \u2726", "Outpost mode is off.")
        y = r.y + S(120)
        for para in self.HIDE_OFF:
            for ln in self.wrap(para, "body", r.w - S(80)):
                self.text(ln, (r.x + S(40), y), "body", TEXT)
                y += S(36)
            y += S(16)
        self.text("(Turn Outpost mode back on from the top bar or Settings to go quiet again.)",
                  (r.x + S(40), r.bottom - S(150)), "small", DIM, maxw=r.w - S(80))
        self.button((r.centerx - S(260), r.bottom - S(104), S(520), S(70)), "Back to the noisy world", ("doom_ok",), CYAN)

    def draw_sheet_hide(self, sh):
        S = self.S
        r = self.sheet_frame(1180, 700, GREEN, "\u2726  OBSERVATION HIDE ENGAGED  \u2726", "Outpost mode: listening only.")
        y = r.y + S(120)
        for para in self.HIDE:
            for ln in self.wrap(para, "body", r.w - S(80)):
                self.text(ln, (r.x + S(40), y), "body", TEXT)
                y += S(36)
            y += S(16)
        self.text("(Turn Outpost mode off from the top bar or Settings to transmit again.)",
                  (r.x + S(40), r.bottom - S(150)), "small", DIM, maxw=r.w - S(80))
        self.button((r.centerx - S(260), r.bottom - S(104), S(520), S(70)), "Shhh, I'm watching", ("doom_ok",), GREEN)

    def open_swap(self):
        self.sheet = {"kind": "swap", "retire": True}

    def draw_sheet_swap(self, sh):
        S = self.S
        e = self.e
        offer = e.ident_offer
        b = core.ident_load()
        if offer:
            sub = (f"New radio connected: {offer['here']}. Your saved identity '{offer['name']}' "
                   f"(from {offer['board'] or 'your old radio'}) can be moved onto it.")
        else:
            sub = ("Your identity key is what other nodes know you by. Move it to the new radio and every contact "
                   "keeps working.")
        r = self.sheet_frame(1500, 1010, PURPLE, "Change radio - keep your identity", sub)
        x, w = r.x + S(36), r.w - S(72)
        y = r.y + S(112)
        cur = 3 if offer else 0
        for i, (head, detail) in enumerate(self.SWAP_STEPS):
            col = CYAN if i == cur else (TEXT if i > cur else DIM)
            pygame.draw.circle(self.scr, col, (x + S(18), y + S(16)), S(18), max(1, S(2)))
            self.text(str(i + 1), (x + S(18), y + S(16)), "bodyb", col, "center")
            self.text(head, (x + S(54), y), "bodyb", col, maxw=w - S(60))
            y += S(36)
            for ln in self.wrap(detail, "small", w - S(60)):
                self.text(ln, (x + S(54), y), "small", DIM)
                y += S(27)
            y += S(14)
        y += S(4)
        for ln in self.wrap("Never run two radios with the same identity at once - it confuses routing for "
                            "everyone. Some firmware builds block exporting or importing keys; if so MeshHop "
                            "says so and changes nothing. The backup stays on this Pi only, and is never put in "
                            "problem reports or shown on the web page.", "small", w):
            self.text(ln, (x, y), "small", AMBER)
            y += S(27)
        y += S(10)
        if b:
            when = time.strftime("%b %d", time.localtime(b.get("saved", 0)))
            state = {"backed_up": "old radio still has it", "retiring": "retiring the old radio",
                     "pending": "old radio retired, waiting for the new radio", "restoring": "moving onto the new radio",
                     "done": "moved" if b.get("restored") else "kept"}.get(b.get("stage"), "")
            self.text(f"Backup on this Pi: {b.get('name', '?')}  ·  {when}  ·  {len(b.get('contacts', []))} contacts, "
                      f"{len(b.get('channels', []))} channels  ·  {state}", (x, y), "small", FAINT, maxw=w)
        by = r.bottom - S(100)
        if e.ident_msg:
            col = CYAN if e.ident_busy else (GREEN if e.ident_done and "Done" in e.ident_msg else AMBER)
            lines = self.wrap(e.ident_msg, "body", w)[:3]
            ly = by - S(14) - S(34) * len(lines)
            for ln in lines:
                self.text(ln, (x, ly), "body", col)
                ly += S(34)
        busy = e.ident_busy
        if offer and not e.ident_done:
            if not offer.get("retired"):
                self.text("Make sure the old radio is unplugged or switched off first.",
                          (x, by - S(150)), "small", AMBER, maxw=w)
            self.button((r.right - S(1010), by, S(250), S(70)), "Not now", ("sheet_close",), DIM, not busy)
            self.button((r.right - S(740), by, S(370), S(70)), "Keep its own identity", ("swap_keep",), BLUE, not busy)
            self.button((r.right - S(350), by, S(314), S(70)), "Working..." if busy else "Move my identity",
                        ("swap_restore",), GREEN, not busy and e.connected)
            return
        box = pygame.Rect(x, by + S(14), S(42), S(42))
        pygame.draw.rect(self.scr, CYAN, box, max(1, S(2)), border_radius=S(8))
        if sh.get("retire"):
            self.text("✓", box.center, "bodyb", CYAN, "center")
        self.text("Give the old radio a new identity afterwards", (box.right + S(16), box.y + S(8)), "body", TEXT)
        self.hits.append((pygame.Rect(box.x, box.y, S(640), box.h), ("swap_toggle",)))
        if e.ident_done:
            self.button((r.right - S(290), by, S(254), S(70)), "Close", ("sheet_close",), CYAN)
        else:
            self.button((r.right - S(560), by, S(250), S(70)), "Cancel", ("sheet_close",), DIM, not busy)
            self.button((r.right - S(290), by, S(254), S(70)), "Working..." if busy else "Back up this radio",
                        ("swap_backup",), GREEN, not busy and e.connected)

    def open_notes(self):
        self.sheet = {"kind": "notes", "scroll": 0, "notes": self.e.release_notes()}
        self.e.dirty = True

    def draw_sheet_feed(self, sh):
        S = self.S
        e = self.e
        d = self.outpost_data()
        foc = self.op_focus or {}
        if foc.get("key"):
            allf = e.op_feed_filtered(foc)
            sub = f"Everything to and from {foc.get('name') or foc['key'][:6].upper()}" + (" and relayed by it" if foc.get("via") else "") + f": {len(allf)} heard, newest first.  Esc or Back to return."
        else:
            allf = list(d["feed"])
            sub = "Everything the radio hears, newest first.  Esc or Back to return."
        r = self.sheet_frame(1500, 980, CYAN, "Live feed", sub)
        self.button((r.right - S(76) - S(180), r.y + S(18), S(160), S(52)), "Back", ("sheet_close",), CYAN)
        if foc.get("key"):
            self.button((r.right - S(76) - S(180) - S(190), r.y + S(18), S(170), S(52)), "Show all", ("opclear",), AMBER)
            if foc.get("mode") != "relay":
                self.button((r.right - S(76) - S(180) - S(190) - S(280), r.y + S(18), S(260), S(52)),
                            "Relayed: " + ("on" if foc.get("via") else "off"), ("opvia",), GREEN if foc.get("via") else DIM)
        body = pygame.Rect(r.x + S(34), r.y + S(104), r.w - S(68), r.h - S(130))
        y, lh = body.y, S(28)
        skip = max(0, int(sh.get("scroll", 0) // S(90)))
        sh["scroll"] = max(0, min(sh.get("scroll", 0), max(0, len(allf) - 1) * S(90)))
        for p in allf[skip:]:
            ls = self.wrap(self.op_feed_line(p), "small", body.w)[:3] or [""]
            if y + lh * len(ls) > body.bottom:
                break
            for i, ln in enumerate(ls):
                self.text(ln, (body.x + (S(30) if i else 0), y), "small", TEXT if i == 0 else DIM)
                y += lh
            y += S(8)

    def draw_sheet_console(self, sh):
        S = self.S
        e = self.e
        shell = sh.get("mode") == "shell"
        r = self.sheet_frame(1500, 980, AMBER if shell else GREEN, "Pi terminal" if shell else "Command console",
                             ("Runs on this Pi as the MeshHop user. " if shell else "Type help for commands. ") +
                             "Up/Down recalls, PgUp/PgDn scrolls, Esc closes.")
        box = pygame.Rect(r.x + S(34), r.y + S(104), r.w - S(68), r.h - S(104) - S(110))
        pygame.draw.rect(self.scr, (0, 0, 0), box, border_radius=S(10))
        pygame.draw.rect(self.scr, (30, 34, 44), box, width=max(1, S(2)), border_radius=S(10))
        lines = []
        for ts, kind, text in list(e.sh_log if shell else e.con_log):
            col = {"in": AMBER if shell else GREEN, "err": RED}.get(kind, TEXT)
            pre = ("$ " if shell else "> ") if kind == "in" else "  "
            wrapped = self.wrap(pre + text, "body", box.w - S(36)) or [pre]
            lines += [(ln, col) for ln in wrapped]
        lh = S(34)
        rows = max(1, (box.h - S(20)) // lh)
        sh["scroll"] = max(0, min(sh.get("scroll", 0), max(0, len(lines) - rows)))
        end = len(lines) - sh["scroll"]
        vis = lines[max(0, end - rows):end]
        y = box.y + S(12)
        for ln, col in vis:
            self.text(ln, (box.x + S(18), y), "body", col)
            y += lh
        ib = pygame.Rect(r.x + S(34), r.bottom - S(90), r.w - S(68), S(56))
        pygame.draw.rect(self.scr, (0, 0, 0), ib, border_radius=S(10))
        pygame.draw.rect(self.scr, AMBER if shell else GREEN, ib, width=max(1, S(2)), border_radius=S(10))
        cur = "_" if int(time.time() * 2) % 2 == 0 else " "
        self.text(("$ " if shell else "> ") + sh["text"] + cur, (ib.x + S(18), ib.y + S(12)), "body", TEXT, maxw=ib.w - S(36))
        if e.dirty is False:
            e.dirty = True

    def draw_sheet_find(self, sh):
        S = self.S
        res = sh["res"]
        r = self.sheet_frame(1500, 980, CYAN, f"Search: {sh['q']}",
                             f"{len(res)} match{'es' if len(res) != 1 else ''}, newest first.  Scroll for more, Esc to close.")
        body = pygame.Rect(r.x + S(34), r.y + S(104), r.w - S(68), r.h - S(130))
        key = (body.w, len(res))
        if sh.get("layout_key") != key:
            lines = []
            for ts, chat, who, text, d in res:
                stamp = time.strftime("%b %d %H:%M", time.localtime(ts))
                lines.append(("bodyb", f"{chat}  ·  {'you' if d == 'out' else who}  ·  {stamp}", CYAN))
                for ln in self.wrap(text, "body", body.w)[:3]:
                    lines.append(("body", ln, TEXT))
                lines.append(("gap", "", None))
            if not res:
                lines.append(("body", "No messages match. Try fewer words.", DIM))
            sh["lines"], sh["layout_key"] = lines, key
        hgt = {"bodyb": S(40), "body": S(36), "gap": S(20)}
        total = sum(hgt[k] for k, _, _ in sh["lines"])
        sh["max"] = max(0, total - body.h)
        sh["scroll"] = max(0, min(sh["scroll"], sh["max"]))
        y = body.y - sh["scroll"]
        prev = self.scr.get_clip()
        self.scr.set_clip(body)
        for kind, txt, col in sh["lines"]:
            h = hgt[kind]
            if kind != "gap" and body.y - h < y < body.bottom:
                self.text(txt, (body.x, y), kind, col, maxw=body.w)
            y += h
        self.scr.set_clip(prev)

    def draw_sheet_notes(self, sh):
        S = self.S
        r = self.sheet_frame(1500, 980, PURPLE, "Release notes",
                             f"You have MeshHop {core.installed_version()}.  Scroll for older versions.")
        body = pygame.Rect(r.x + S(34), r.y + S(104), r.w - S(68), r.h - S(130))
        # lay everything out once per width, then draw the visible part
        key = (body.w, len(sh["notes"]))
        if sh.get("layout_key") != key:
            lines = []
            for c in sh["notes"]:
                tag = "  ·  not installed yet" if c.get("new") else ("  ·  installed" if c["version"] ==
                                                                     core.installed_version() else "")
                lines.append(("head", f"{c['version']}   {c.get('date', '')}{tag}", MAGENTA if c.get("new") else CYAN))
                for ln in self.wrap(str(c.get("notes", "")), "bodyb", body.w):
                    lines.append(("bodyb", ln, TEXT))
                for d in c.get("details") or []:
                    for i, ln in enumerate(self.wrap(d, "body", body.w - S(40))):
                        lines.append(("body", ("•  " if i == 0 else "    ") + ln, DIM))
                lines.append(("gap", "", None))
            sh["lines"], sh["layout_key"] = lines, key
        hgt = {"head": S(50), "bodyb": S(40), "body": S(36), "gap": S(26)}
        total = sum(hgt[k] for k, _, _ in sh["lines"])
        sh["max"] = max(0, total - body.h)
        sh["scroll"] = max(0, min(sh["scroll"], sh["max"]))
        y = body.y - sh["scroll"]
        prev = self.scr.get_clip()
        self.scr.set_clip(body)
        for kind, txt, col in sh["lines"]:
            h = hgt[kind]
            if kind != "gap" and body.y - h < y < body.bottom:
                self.text(txt, (body.x, y), "title" if kind == "head" else kind, col, maxw=body.w)
            y += h
        self.scr.set_clip(prev)
        if sh["max"]:
            frac = sh["scroll"] / sh["max"]
            bar = pygame.Rect(r.right - S(18), body.y, S(6), body.h)
            pygame.draw.rect(self.scr, TILE_EDGE, bar, border_radius=S(3))
            th = max(S(40), int(body.h * body.h / (total or 1)))
            pygame.draw.rect(self.scr, PURPLE, (bar.x, bar.y + int((body.h - th) * frac), bar.w, th),
                             border_radius=S(3))

    def open_nick(self, ct, back=True):
        F = lambda key, label, typ, value, **kw: dict(key=key, label=label, type=typ, value=value, **kw)  # noqa: E731
        real = clean(ct.get("adv_name") or ct.get("public_key", "")[:8])
        self.sheet = {
            "kind": "form", "title": "Nickname", "focus": 0, "msg": "", "busy": False, "ct": ct, "back": back,
            "save": self.save_nick, "size": (1100, 560), "accent": MAGENTA,
            "sub": f"Shown instead of \u201c{real}\u201d everywhere on this Pi. Only you see it.",
            "fields": [F("nick", "Nickname (leave empty to remove)", "text", self.e.nick(ct.get("public_key")) or "",
                         maxlen=31, pos=(0, 0), wide=True, hint=real)],
        }
        self.e.dirty = True

    def save_nick(self):
        sh = self.sheet
        ct = sh["ct"]
        msg = self.e.set_nick(ct.get("public_key", ""), self.form_values()["nick"])
        self.e.set_status(msg)
        self.sheet = {"kind": "node", "ct": ct} if sh.get("back", True) else None   # back where it was opened

    def open_request(self):
        F = lambda key, label, typ, value, **kw: dict(key=key, label=label, type=typ, value=value, **kw)  # noqa: E731
        self.sheet = {
            "kind": "form", "title": "Request a feature", "focus": 0, "msg": "", "busy": False,
            "save": self.save_request, "size": (1240, 600), "accent": CYAN, "save_label": "Send request",
            "sub": "Something you'd like MeshHop to do? It goes straight to the developer. Needs internet.",
            "fields": [F("idea", "Your idea", "text", "", maxlen=2000, pos=(0, 0), wide=True,
                         hint="e.g. a sound when a message arrives")],
        }
        self.e.dirty = True

    def save_request(self):
        sh = self.sheet
        idea = self.form_values()["idea"].strip()
        sh["busy"], sh["msg"] = True, "Sending..."

        async def go():
            ok, msg = await self.e.send_request(idea)
            sh["busy"], sh["msg"] = False, msg
            if ok:
                self.form_field("idea")["value"] = ""
            self.e.dirty = True
        asyncio.create_task(go())

    def open_report(self):
        try:
            src = getattr(self, "shot_before", None) if self.screen == "system" else None
            self.report_shot = src if src is not None else self.scr.copy()
        except Exception:
            self.report_shot = None
        F = lambda key, label, typ, value, **kw: dict(key=key, label=label, type=typ, value=value, **kw)  # noqa: E731
        self.sheet = {
            "kind": "form", "title": "Report a problem", "focus": 0, "msg": "", "busy": False,
            "save": self.save_report, "size": (1240, 640), "accent": MAGENTA, "save_label": "Send report",
            "sub": "Sends MeshHop's logs and system details to the developer so they can see what went wrong.",
            "fields": [F("note", "What happened? (optional)", "text", "", maxlen=2000, pos=(0, 0), wide=True,
                         hint="e.g. the screen froze after about 30 seconds"),
                       F("shot", "Screenshot", "choice", "yes", pos=(0, 1), wide=True,
                         choices=[("yes", "Attach a screenshot of the screen you were just on"),
                                  ("no", "Don't attach a screenshot")])],
            "note": ["Included: MeshHop and system logs, radio/USB details, settings (no passwords).",
                     "Not included: your messages or contacts. A screenshot may show what was on screen.", "Needs internet."],
        }
        self.e.dirty = True

    def save_report(self):
        sh = self.sheet
        note = self.form_values()["note"].strip()
        sh["busy"], sh["msg"] = True, "Collecting logs and sending..."
        shot = None
        surf = getattr(self, "report_shot", None)
        if self.form_values().get("shot") == "yes" and surf is not None:
            try:
                shot = os.path.join(DATA_DIR, "reports", "screenshot.jpg")
                os.makedirs(os.path.dirname(shot), exist_ok=True)
                pygame.image.save(surf, shot)
            except Exception as ex:
                dlog("report screenshot failed: %r" % (ex,))
                shot = None

        async def go():
            ok, msg = await self.e.send_report(note, shot=shot)
            sh["busy"] = False
            sh["msg"] = msg
            if ok:
                self.form_field("note")["value"] = ""
            self.e.dirty = True
        asyncio.create_task(go())

    def web_note(self, st):
        if st["on"]:
            return [("Open in a browser:  " + "   or   ".join(st["urls"][:2]), GREEN),
                    "Anyone with the password can send messages as this node - pick a good one."]
        if st["enabled"] and st.get("error"):
            return [(st["error"], RED)]
        return ["When it's on, the address to open is shown here.",
                "It only works on this network (Wi-Fi or Ethernet). Off by default."]

    def save_web(self):
        sh = self.sheet
        v = self.form_values()
        pw = v["password"]
        ok, msg = self.e.web_configure(password=pw or None, port=v["port"].strip() or "8080")
        if ok:
            ok, msg = self.e.web_configure(enabled=bool(v["enabled"]))
        if not ok:
            sh["msg"] = msg if "must" in msg or "first" in msg else "Check the settings - " + msg
            return
        self.form_field("password")["value"] = ""
        sh["msg"] = ("Saved. " + ("Password changed - browsers need to log in again. " if pw else "")
                     + ("Starting..." if v["enabled"] else "Remote access is off."))

        async def refresh():
            await asyncio.sleep(3.5)
            if self.sheet is sh:
                st = self.e.web_status()
                sh["note"] = self.web_note(st)
                sh["msg"] = "Remote access is on." if st["on"] else sh["msg"] if not v["enabled"] else st.get("error") or sh["msg"]
                self.e.dirty = True
        asyncio.create_task(refresh())

    def form_values(self):
        return {f["key"]: f["value"] for f in self.sheet["fields"]}

    def form_field(self, key):
        for f in self.sheet["fields"]:
            if f["key"] == key:
                return f

    def form_changed(self, f):
        """Keep the region preset and the four radio fields in step."""
        usa = core.RADIO_PRESETS["usa"]
        if f["key"] == "preset" and f["value"] == "usa":
            self.form_field("freq")["value"] = f"{usa[0]:.3f}"
            self.form_field("bw")["value"] = usa[1]
            self.form_field("sf")["value"] = usa[2]
            self.form_field("cr")["value"] = usa[3]
        elif f.get("radio"):
            try:
                cur = (float(self.form_field("freq")["value"]), float(self.form_field("bw")["value"]),
                       int(self.form_field("sf")["value"]), int(self.form_field("cr")["value"]))
                same = all(abs(a - b) < 0.0005 for a, b in zip(cur, usa))
            except ValueError:
                same = False
            self.form_field("preset")["value"] = "usa" if same else "custom"

    def save_settings(self):
        v = self.form_values()
        o = self.sheet["orig"]
        try:
            name = v["name"].strip()
            if not name or len(name.encode()) > 31:
                raise ValueError("Name must be 1-31 characters")
            freq = float(v["freq"])
            if not 137 <= freq <= 1020:
                raise ValueError("Frequency must be in MHz, e.g. 910.525")
            tx = int(v["tx_power"])
            mx = o["max_tx_power"] or 30
            if not 1 <= tx <= mx:
                raise ValueError(f"TX power must be 1-{mx} dBm")
            lat = float(v["lat"]) if v["lat"].strip() else 0.0
            lon = float(v["lon"]) if v["lon"].strip() else 0.0
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                raise ValueError("Latitude must be -90..90 and longitude -180..180")
        except ValueError as ex:
            msg = str(ex)
            self.sheet["msg"] = msg if "must" in msg else "Check the numbers - " + msg
            return
        new = dict(name=name, freq=freq, bw=float(v["bw"]), sf=int(v["sf"]), cr=int(v["cr"]), tx_power=tx,
                   lat=lat, lon=lon, share_loc=bool(v["share_loc"]), manual_add=bool(v["manual_add"]),
                   path_hash=int(v["path_hash"]), multi_acks=bool(v["multi_acks"]), battery=v["battery"],
                   scope=self.clean_scope(v.get("scope", "")))
        sheet = self.sheet
        sheet["busy"], sheet["msg"] = True, "Saving to the radio..."

        async def go():
            ok, msg = await self.e.apply_settings(new)
            sheet["busy"] = False
            if ok and self.sheet is sheet:
                self.sheet = None
            else:
                sheet["msg"] = msg
            self.e.dirty = True
        asyncio.create_task(go())

    def sheet_frame(self, w, h, accent, title, sub=None):
        S = self.S
        dim = pygame.Surface((self.W, self.H), pygame.SRCALPHA)
        dim.fill((0, 0, 10, 170))
        self.scr.blit(dim, (0, 0))
        self.hits = []
        r = pygame.Rect(0, 0, min(S(w), self.W - S(40)), min(S(h), self.H - S(40)))
        r.center = (self.W // 2, self.H // 2)
        self.panel(r, accent, hi=True)
        self.text(title, (r.x + S(32), r.y + S(22)), "title", TEXT)
        if sub:
            self.text(sub, (r.x + S(34), r.y + S(66)), "small", DIM, maxw=r.w - S(140))
        self.button((r.right - S(76), r.y + S(18), S(52), S(52)), "×", ("sheet_close",), DIM)
        return r

    def solid_under(self, r, rad=None):
        """An opaque base under a popup, so the glass look's see-through panels never let the screen behind show
        through the text."""
        light = _lum(BG_TOP) > 0.4
        base = _mix(PANEL[:3], BG_TOP[:3], 0.5)
        base = _mix(base, (255, 255, 255) if light else (0, 0, 0), 0.12)
        rad = rad if rad is not None else self.S({"classic": 18, "glass": 28, "minimal": 8}.get(SKIN, 18))
        pygame.draw.rect(self.scr, base, r, border_radius=rad)

    def draw_sheet(self):
        getattr(self, "draw_sheet_" + self.sheet["kind"])(self.sheet)

    def draw_sheet_form(self, sh):
        S = self.S
        r = self.sheet_frame(*sh.get("size", (1240, 900)), sh.get("accent", PURPLE), sh["title"],
                             sh.get("sub", "Saved on the radio. Region, path hash and ACK choices are re-applied "
                                           "each time it connects."))
        fields = sh["fields"]
        colw = (r.w - S(96)) // 2
        place = lambda i, f: f.get("pos") or ((0, i) if i < 7 else (1, i - 7))
        rowh = S(92) if max(place(i, f)[1] for i, f in enumerate(fields)) < 8 else S(82)
        y0 = r.y + S(110)
        now = time.time()
        for i, f in enumerate(fields):
            col, row = place(i, f)
            x = r.x + S(32) + col * (colw + S(32))
            y = y0 + row * rowh
            self.text(f["label"], (x, y), "small", FAINT)
            box = pygame.Rect(x, y + S(26), (r.w - S(64)) if f.get("wide") else colw, S(52))
            foc = sh["focus"] == i
            s = pygame.Surface(box.size, pygame.SRCALPHA)
            pygame.draw.rect(s, FIELD_BG, (0, 0, *box.size), border_radius=S(10))
            pygame.draw.rect(s, (*(CYAN if foc else PURPLE), 230 if foc else 120), (0, 0, *box.size),
                             width=max(1, S(2)), border_radius=S(10))
            self.scr.blit(s, box.topleft)
            if f["type"] == "text":
                val = str(f["value"])
                if f.get("secret"):
                    val = "•" * len(val)
                fit = box.w - S(40)
                while len(val) > 1 and self.f["body"].width(val) > fit:   # long text: show its end
                    val = val[1:]
                shown = val + ("▏" if foc and int(now * 2) % 2 == 0 else "")
                if val or foc:
                    self.text(shown, (box.x + S(16), box.y + S(12)), "body", TEXT, maxw=box.w - S(30))
                elif f.get("hint"):
                    self.text(f["hint"], (box.x + S(16), box.y + S(14)), "small", FAINT, maxw=box.w - S(30))
                self.hits.append((box, ("focus", i)))
                self.type_rects.append(pygame.Rect(box))
            else:
                lab = next((l for v, l in f["choices"] if v == f["value"]), str(f["value"]))
                self.text("◂", (box.x + S(14), box.centery), "bodyb", CYAN, "midleft")
                self.text(lab, box.center, "body", TEXT, "center", maxw=box.w - S(100))
                self.text("▸", (box.right - S(14), box.centery), "bodyb", CYAN, "midright")
                left = pygame.Rect(box.x, box.y, box.w // 3, box.h)
                self.hits.append((box, ("cycle", i, 1)))
                self.hits.append((left, ("cycle", i, -1)))
        if sh.get("extra"):
            lab, act_, col_ = sh["extra"]
            self.button((r.x + S(64) + colw, y0 + rowh + S(26), colw, S(52)), lab, act_, col_)
        by = r.bottom - S(100)
        ny = y0 + (max((f.get("pos") or (0, 0))[1] for f in fields) + 1) * rowh + S(10)
        for line in sh.get("note", []):
            col = line[1] if isinstance(line, tuple) else DIM
            txt = line[0] if isinstance(line, tuple) else line
            self.text(txt, (r.x + S(32), ny), "body", col, maxw=r.w - S(64))
            ny += S(38)
        if self.form_field("preset") and self.form_field("preset")["value"] == "custom":
            self.text("Custom radio settings only work with nodes that use exactly the same ones.",
                      (r.x + S(32), by - S(44)), "small", AMBER, maxw=r.w - S(64))
        if sh["msg"]:
            col = RED if not sh["busy"] and ("must" in sh["msg"] or "refused" in sh["msg"].lower()
                                              or "Check" in sh["msg"] or "not" in sh["msg"]) else CYAN
            self.text(sh["msg"], (r.x + S(32), by + S(22)), "body", col, maxw=r.w - S(620))
        self.button((r.right - S(560), by, S(250), S(70)), "Cancel", ("sheet_close",), DIM)
        self.button((r.right - S(290), by, S(258), S(70)),
                    ("Working..." if sh.get("save_label") else "Saving...") if sh["busy"] else sh.get("save_label", "Save"),
                    ("form_save",), GREEN, not sh["busy"])

    def node_type(self, ct):
        return {1: "companion", 2: "repeater", 3: "room server", 4: "sensor"}.get(ct.get("type"), "node")

    def draw_sheet_node(self, sh):
        S = self.S
        e = self.e
        ct = sh["ct"]
        pk = ct.get("public_key", "")
        pending = sh.get("pending")
        name = e.cname(ct)
        real = clean(ct.get("adv_name") or pk[:8])
        r = self.sheet_frame(1000, 700, AMBER, name,
                             self.node_type(ct).capitalize() + ("  ·  heard, not in your contacts yet" if pending else ""))
        if not pending:
            self.button((r.right - S(330), r.y + S(18), S(240), S(52)), "Nickname", ("nick_sheet", ct), MAGENTA)
            fav = e.is_fav(pk)
            self.button((r.right - S(580), r.y + S(18), S(234), S(52)), "★ Favorite" if fav else "☆ Favorite",
                        ("fav", ct), AMBER if fav else DIM)
        stored = ("on the radio" if (pk in e.radio_contacts()) else
                  "on the Pi - loaded onto the radio automatically when needed")
        rows = ([("Real name", real)] if name != real else []) + [("Stored", stored), ("Route", e.route_text(ct) or "-"),
                ("Last advert", e.ago(ct["last_advert"]) if ct.get("last_advert") else "-")]
        lat, lon = ct.get("adv_lat") or 0, ct.get("adv_lon") or 0
        if lat or lon:
            d = e.distance_text(ct)
            rows.append(("Location", f"{lat:.5f}, {lon:.5f}" + (f"   ({d})" if d and "set" not in d else "")))
        if ct.get("type") in (1, 3) and not pending:
            rows.append(("Delivery", e.delivery_line("dm:" + pk[:12])))
        rows.append(("Public key", pk[:32]))
        rows.append(("", pk[32:]))
        y = r.y + S(116)
        for k, v in rows:
            self.text(k, (r.x + S(34), y), "small", FAINT)
            self.text(v, (r.x + S(230), y - S(2)), "mono" if k in ("Public key", "") else "body", TEXT,
                      maxw=r.w - S(270))
            y += S(46)
        by = r.bottom - S(110)
        bw = (r.w - S(64) - S(5 * 16)) // 6
        x = r.x + S(32)
        chat = ct.get("type") in (1, 3)
        if pending:
            self.button((x, by, bw * 2 + S(16), S(72)), "Add to contacts", ("node_add", ct), GREEN, e.connected)
            self.button((x + 2 * (bw + S(16)), by, bw, S(72)), "QR code", ("node_qr", ct), CYAN)
            return
        self.button((x, by, bw, S(72)), "Message", ("node_msg", ct), CYAN, chat)
        x += bw + S(16)
        self.button((x, by, bw, S(72)), "Tools", ("tools", ct), BLUE)
        x += bw + S(16)
        self.button((x, by, bw, S(72)), "Reset route", ("node_reset", ct), PURPLE, e.connected)
        x += bw + S(16)
        self.button((x, by, bw, S(72)), "Share", ("node_share", ct), BLUE, e.connected)
        x += bw + S(16)
        self.button((x, by, bw, S(72)), "QR code", ("node_qr", ct), CYAN)
        x += bw + S(16)
        self.button((x, by, bw, S(72)), "Remove", ("confirm", f"Remove {name[:24]} from contacts?",
                                                     ("node_remove", ct)), RED, e.connected)
        self.text("Tools: ping, trace, login, status.   Reset route: find a fresh path.   Share: send this contact to nodes in range.   QR code: add it from a phone.", (r.x + S(34), by - S(40)), "tiny", DIM, maxw=r.w - S(68))

    def draw_sheet_add(self, sh):
        S = self.S
        e = self.e
        manual = bool(e.settings_now().get("manual_add"))
        r = self.sheet_frame(1240, 900, GREEN, "Add contacts",
                             "Your radio is set to choose which nodes to add." if manual else
                             "Your radio adds every node it hears automatically.")
        self.button((r.right - S(430), r.y + S(18), S(330), S(52)),
                    "Auto-add: OFF" if manual else "Auto-add: ON", ("autoadd_toggle",), AMBER, e.connected)
        y = r.y + S(110)
        self.text("HEARD NEARBY", (r.x + S(34), y), "head", GREEN)
        items = sorted(e.pending.values(), key=lambda c: c.get("_heard", 0), reverse=True)
        y += S(40)
        list_h = S(420)
        if not items:
            msg = ("No new nodes heard yet. When a node that isn't a contact sends an advert, it shows up here."
                   if manual else "Nothing waiting: with auto-add on, new nodes go straight into your contacts. "
                   "Turn auto-add off (top right) to pick them yourself.")
            for i, line in enumerate(self.wrap(msg, "body", r.w - S(80))[:4]):
                self.text(line, (r.x + S(34), y + i * S(36)), "body", DIM)
        rowh = S(64)
        for i, ct in enumerate(items[: list_h // rowh]):
            ry = y + i * rowh
            name = self.e.cname(ct)
            self.text(name, (r.x + S(34), ry + S(12)), "bodyb", TEXT, maxw=S(420))
            self.text(f"{self.node_type(ct)}  ·  {e.ago(ct.get('_heard', 0))}", (r.x + S(480), ry + S(16)),
                      "small", DIM, maxw=S(330))
            self.button((r.right - S(380), ry + S(4), S(160), S(52)), "Details", ("node_pending", ct), CYAN)
            self.button((r.right - S(200), ry + S(4), S(168), S(52)), "Add", ("node_add", ct), GREEN, e.connected)
        if len(items) > list_h // rowh:
            self.text(f"+ {len(items) - list_h // rowh} more", (r.x + S(34), y + list_h), "small", DIM)
        y = r.bottom - S(250)
        self.text("IMPORT A CONTACT CARD", (r.x + S(34), y), "head", GREEN)
        self.text("Type the meshcore://… card from another node (MeshHop's “My contact card”, or a contact/add link).",
                  (r.x + S(34), y + S(30)), "small", DIM, maxw=r.w - S(68))
        box = pygame.Rect(r.x + S(32), y + S(70), r.w - S(64) - S(260), S(56))
        foc = sh.get("focus") == "card"
        s = pygame.Surface(box.size, pygame.SRCALPHA)
        pygame.draw.rect(s, FIELD_BG, (0, 0, *box.size), border_radius=S(10))
        pygame.draw.rect(s, (*(CYAN if foc else GREEN), 230 if foc else 110), (0, 0, *box.size), width=max(1, S(2)),
                         border_radius=S(10))
        self.scr.blit(s, box.topleft)
        txt = sh.get("text", "")
        if txt or foc:
            shown = txt[-90:] + ("▏" if foc and int(time.time() * 2) % 2 == 0 else "")
            self.text(shown, (box.x + S(14), box.y + S(15)), "mono", TEXT, maxw=box.w - S(28))
        else:
            self.text("meshcore://…", (box.x + S(14), box.y + S(15)), "mono", FAINT)
        self.hits.append((box, ("focus", "card")))
        self.button((box.right + S(20), box.y - S(4), S(240), S(64)), "Import", ("import",), GREEN,
                    e.connected and bool(txt.strip()))
        self.text(sh.get("msg", ""), (r.x + S(34), r.bottom - S(86)), "small", AMBER, maxw=r.w - S(68))
        self.button((r.x + S(32), r.bottom - S(56) - S(8), S(330), S(52)), "Show my contact card", ("card",), MAGENTA)

    def map_choice(self, sh):
        if sh["region"] == 0 and sh.get("view"):
            w, s_, e_, n = sh["view"]
            return f"Area near {(s_ + n) / 2:.2f}, {(w + e_) / 2:.2f}", sh["view"]
        name, bbox = mapdata.REGIONS[max(0, sh["region"] - 1)]
        return name, bbox

    def draw_sheet_maps(self, sh):
        S = self.S
        dls = self.downloads
        free, total = dls.disk()
        r = self.sheet_frame(1400, 920, GREEN, "Offline maps",
                             f"Street maps stored on this Pi, so the map works with no internet.  "
                             f"SD card: {mapdata.fmt_bytes(free)} free of {mapdata.fmt_bytes(total)}")
        y = r.y + S(108)
        self.text("ON THIS PI", (r.x + S(34), y), "head", GREEN)
        y += S(40)
        rows = dls.listing()
        if not rows:
            self.text("No offline maps yet - pick a region below and press Download.", (r.x + S(34), y), "body", DIM)
        rowh = S(70)
        for row in rows[:6]:
            self.text(row["name"], (r.x + S(34), y + S(6)), "bodyb", TEXT, maxw=S(470))
            self.text(row["detail"], (r.x + S(34), y + S(38)), "tiny", DIM, maxw=S(470))
            sx = r.x + S(530)
            st = row["state"]
            if st in ("downloading", "measuring", "queued", "paused", "error", "starting", "finding", "measured"):
                pct = row.get("pct")
                if pct is not None:
                    self.bar((sx, y + S(16), S(330), S(14)), pct / 100, GREEN if st != "error" else RED)
                self.text(row["msg"], (sx, y + S(38)), "tiny", RED if st == "error" else DIM, maxw=S(460))
            else:
                self.text(f"Ready  ·  {mapdata.fmt_bytes(row['size'])}", (sx, y + S(18)), "body", GREEN)
            bx = r.right - S(34)
            bx -= S(150)
            self.button((bx, y + S(8), S(150), S(52)), "Delete",
                        ("confirm", f"Delete the {row['name'][:28]} map?", ("map_del", row["path"])), RED)
            if st in ("downloading", "measuring", "queued", "starting", "finding", "measured"):
                bx -= S(166)
                self.button((bx, y + S(8), S(150), S(52)), "Pause", ("map_pause", row["path"]), AMBER)
            elif st in ("paused", "error"):
                bx -= S(166)
                self.button((bx, y + S(8), S(150), S(52)), "Resume", ("map_resume", row["path"]), CYAN)
            y += rowh
        y = r.bottom - S(330)
        self.text("ADD A REGION", (r.x + S(34), y), "head", GREEN)
        name, bbox = self.map_choice(sh)
        mz, dname = mapdata.DETAILS[sh["detail"]]
        colw = (r.w - S(100)) // 2
        for i, (lab, val, key) in enumerate((("Region", name, "region"), ("Detail", dname, "detail"))):
            x = r.x + S(34) + i * (colw + S(32))
            self.text(lab, (x, y + S(36)), "small", FAINT)
            box = pygame.Rect(x, y + S(62), colw, S(56))
            surf = self.rrect(box.w, box.h, S(10), [(FIELD_BG, 0, None), ((*GREEN, 120), max(1, S(2)), None)])
            self.scr.blit(surf, box.topleft)
            self.text("◂", (box.x + S(16), box.centery), "bodyb", GREEN, "midleft")
            self.text(val, box.center, "body", TEXT, "center", maxw=box.w - S(110))
            self.text("▸", (box.right - S(16), box.centery), "bodyb", GREEN, "midright")
            self.hits.append((box, ("mapsel", key, 1)))
            self.hits.append((pygame.Rect(box.x, box.y, box.w // 3, box.h), ("mapsel", key, -1)))
        est = mapdata.estimate_bytes(bbox, mz)
        note = f"Estimated download: about {mapdata.fmt_bytes(est)}"
        if est > free:
            note += "  -  more than the free space!"
        self.text(note, (r.x + S(34), y + S(140)), "body", AMBER if est > free else DIM)
        self.text("Size is measured before download. Pause any time; it resumes after a restart.",
                  (r.x + S(34), y + S(180)), "tiny", FAINT, maxw=r.w - S(420))
        self.text("A small world overview map is added with your first region.",
                  (r.x + S(34), y + S(206)), "tiny", FAINT, maxw=r.w - S(420))
        self.button((r.right - S(360), y + S(132), S(326), S(70)), "Download", ("map_dl",), GREEN)
        if sh.get("msg"):
            self.text(sh["msg"], (r.x + S(34), r.bottom - S(56)), "small", CYAN, maxw=r.w - S(68))
        self.text(mapdata.ATTRIBUTION, (r.right - S(34), r.bottom - S(30)), "tiny", FAINT, "bottomright")

    def qr_surface(self, data, size):
        key = (data, size)
        if getattr(self, "_qr", (None, None))[0] == key:
            return self._qr[1]
        surf = None
        try:
            import qrcode
            q = qrcode.QRCode(border=2, error_correction=qrcode.constants.ERROR_CORRECT_L)
            q.add_data(data)
            q.make(fit=True)
            m = q.get_matrix()
            n = len(m)
            cell = max(1, size // n)
            surf = pygame.Surface((n * cell, n * cell))
            surf.fill((255, 255, 255))
            for yy, row in enumerate(m):
                for xx, v in enumerate(row):
                    if v:
                        surf.fill((0, 0, 0), (xx * cell, yy * cell, cell, cell))
        except Exception as ex:
            log(f"QR code unavailable: {ex!r}")
        self._qr = (key, surf)
        return surf

    def draw_sheet_away(self, sh):
        """Away from home: the phone app over Tailscale (sign-in QR, then the address to use)."""
        S = self.S
        e = self.e
        r = self.sheet_frame(1240, 820, MAGENTA, "Away from home",
                             "Use the phone app anywhere - any phone browser, no extra app. The Pi does the work with Tailscale (free).")
        if not e.away_busy and time.time() - getattr(e, "away_t", 0) > 4 and not sh.get("polling"):
            sh["polling"] = True

            async def poll():
                await e.away_cmd("status")
                sh["polling"] = False
            asyncio.create_task(poll())
        a = getattr(e, "away", None) or {}
        x, w = r.x + S(40), r.w - S(80)
        pos = {"y": r.y + S(112), "tx": x}

        def para(t, col=TEXT, font="body"):
            for ln in self.wrap(t, font, w - (pos["tx"] - x)):
                self.text(ln, (pos["tx"], pos["y"]), font, col)
                pos["y"] += S(36)
            pos["y"] += S(8)

        def qr(data, size):
            qs = self.qr_surface(data, S(size))
            if qs:
                self.scr.blit(qs, (x, pos["y"]))
                pos["tx"] = x + qs.get_width() + S(36)
        by = r.bottom - S(100)
        if core.offline_mode():
            para("Offline mode is on, so away-from-home access is off. Turn offline mode off (System screen) to use it.", AMBER)
        elif e.away_busy:
            para(e.away_msg or "Working on it...", CYAN, "bodyb")
            para("Installing Tailscale the first time takes a minute or two.", DIM)
        elif not a:
            para("Checking...", DIM)
        elif not a.get("installed"):
            for t in ("Right now the phone app only works on your home Wi-Fi. Set this up once and it works anywhere "
                      "your phone has signal - in its normal web browser, nothing to install on the phone.",
                      "1.  Press Set up. The Pi installs Tailscale (free).",
                      "2.  Scan the code that appears and sign in (or make a free account). This is only for the Pi.",
                      "3.  Open the https:// address shown here on your phone and add it to your home screen."):
                para(t)
            self.button((r.right - S(420), by, S(388), S(70)), "Set up", ("away", "setup"), MAGENTA)
        elif a.get("state") == "Running" and e.away_url():
            url = e.away_url()
            qr(url, 300)
            para("Ready.", GREEN, "bodyb")
            para("Open this on any phone or computer, anywhere (scan the code):")
            para(url, CYAN, "bodyb")
            if not e.web_status()["on"]:
                para("Remote access is off - turn it on (Remote access screen) or nothing will answer.", AMBER)
            para("It's on the internet, so your remote access password is what keeps it private - make it a good one.",
                 DIM, "small")
            self.button((r.right - S(420), by, S(388), S(70)), "Turn off",
                        ("confirm", "Turn off away-from-home access?", ("away", "down")), DIM)
        elif a.get("state") == "Running":
            if a.get("enable_url"):
                qr(a["enable_url"], 300)
                para("One more step", MAGENTA, "bodyb")
                para("Tailscale needs permission to give this Pi a public address (Funnel). Scan the code, allow it, "
                     "then press Turn on.")
            else:
                para("Signed in. Press Turn on to make the address.")
            self.button((r.right - S(420), by, S(388), S(70)), "Turn on", ("away", "up"), MAGENTA)
        elif a.get("auth_url"):
            qr(a["auth_url"], 340)
            para("Sign in to Tailscale", MAGENTA, "bodyb")
            para("Scan this code with your phone and sign in, or make a free account. You only do this once, "
                 "and only for the Pi - nothing gets installed on the phone.")
            para(a["auth_url"], DIM, "small")
        else:
            para("Tailscale is installed but turned off.")
            self.button((r.right - S(420), by, S(388), S(70)), "Turn on", ("away", "up"), MAGENTA)
        if a.get("error") and not e.away_busy:
            self.text(a["error"], (r.x + S(40), by - S(40)), "small", RED, maxw=r.w - S(80))
        self.button((r.x + S(32), by, S(250), S(70)), "Back", ("web",), DIM)

    def field(self, rect, value, focus, placeholder, secret=False, action=None):
        """A one-line text box in a sheet."""
        S = self.S
        box = pygame.Rect(rect)
        s = pygame.Surface(box.size, pygame.SRCALPHA)
        pygame.draw.rect(s, FIELD_BG, (0, 0, *box.size), border_radius=S(10))
        pygame.draw.rect(s, (*(CYAN if focus else DIM), 230 if focus else 110), (0, 0, *box.size), width=max(1, S(2)),
                         border_radius=S(10))
        self.scr.blit(s, box.topleft)
        shown = ("•" * len(value)) if secret else value
        if shown or focus:
            shown = shown[-70:] + ("▏" if focus and int(time.time() * 2) % 2 == 0 else "")
            self.text(shown, (box.x + S(14), box.centery), "mono", TEXT, "midleft", maxw=box.w - S(28))
        else:
            self.text(placeholder, (box.x + S(14), box.centery), "small", FAINT, "midleft", maxw=box.w - S(28))
        if action:
            self.hits.append((box, action))
        return box

    def draw_sheet_tools(self, sh):
        """Node tools: ping, status, telemetry, neighbours, login and a command console."""
        S = self.S
        e = self.e
        ct = sh["ct"]
        pk = ct.get("public_key", "")
        kind = ct.get("type")
        server = kind in (2, 3, 4)                    # repeater / room / sensor: login, status, commands
        r = self.sheet_frame(1500, 980, BLUE, f"Tools  ·  {e.cname(ct)}",
                             self.node_type(ct).capitalize() + "  ·  " + (e.route_text(ct) or "no route yet"))
        x, y = r.x + S(32), r.y + S(108)
        tools = [("ping", "Ping"), ("telemetry", "Telemetry")]
        if server:
            tools += [("trace", "Trace"), ("status", "Status"), ("neighbours", "Neighbours")]
        bw = S(200)
        for t, lab in tools:
            self.button((x, y, bw, S(62)), lab, ("tool", t), BLUE, e.connected)
            x += bw + S(16)
        if server:
            ly = y + S(86)
            saved = pk in e.logins()
            self.text("Login", (r.x + S(34), ly + S(16)), "bodyb", TEXT)
            self.field((r.x + S(150), ly, S(470), S(58)), sh.get("pwd", ""), sh.get("focus") == "pwd",
                       "password (blank = guest" + (", or the saved one)" if saved else ")"), True, ("tfocus", "pwd"))
            self.button((r.x + S(640), ly, S(200), S(58)), "Log in", ("tool", "login"), GREEN, e.connected)
            self.button((r.x + S(856), ly, S(300), S(58)), ("☑" if sh.get("remember") else "☐") + " Remember it",
                        ("tremember",), DIM)
            y = ly
        # output
        oy = y + S(84)
        out = pygame.Rect(r.x + S(32), oy, r.w - S(64), r.bottom - S(120) - oy)
        pygame.draw.rect(self.scr, INK, out, border_radius=S(12))
        lines = e.tool_lines(pk)
        lh = S(32)
        rows = []
        for ln in lines:
            col = {"ok": GREEN, "err": RED, "cmd": CYAN, "reply": TEXT}.get(ln["kind"], DIM)
            for w in self.wrap(f"{core.hm(ln['ts'])}  {ln['text']}", "small", out.w - S(32)):
                rows.append((w, col))
        rows = rows[-max(1, (out.h - S(20)) // lh):]
        if not rows:
            rows = [("Pick a tool above. Replies show up here." + (" Repeaters and rooms usually need a login "
                     "(blank password = guest) before Status, Neighbours and commands work." if server else ""), FAINT)]
        ty = out.y + S(12)
        for w, col in rows:
            self.text(w, (out.x + S(16), ty), "small", col, maxw=out.w - S(32))
            ty += lh
        # command console
        cy = r.bottom - S(100)
        if server:
            self.field((r.x + S(32), cy, r.w - S(64) - S(220), S(62)), sh.get("cmd", ""), sh.get("focus") == "cmd",
                       "command, e.g.  ver   clock   neighbors   get radio   advert   (Enter sends)", False,
                       ("tfocus", "cmd"))
            self.button((r.right - S(32) - S(200), cy, S(200), S(62)), "Send", ("tool", "cmd"), MAGENTA,
                        e.connected and bool(sh.get("cmd", "").strip()))
        else:
            self.text("Ping finds the current route both ways and times the reply. Telemetry asks for any battery / "
                      "sensor readings the node shares with you.", (r.x + S(34), cy + S(10)), "small", DIM,
                      maxw=r.w - S(68))

    def rcard(self, rect, accent, title, big, lines, big_col=None):
        """One dashboard card: coloured heading, a big value, and a few detail lines."""
        S = self.S
        r = self.panel(rect, accent)
        self.text(title.upper(), (r.x + S(22), r.y + S(18)), "head", accent)
        self.text(big if big not in (None, "") else "—", (r.x + S(22), r.y + S(46)), "big", big_col or TEXT,
                  maxw=r.w - S(44))
        y = r.y + S(112)
        for ln in lines:
            if ln:
                self.text(ln, (r.x + S(22), y), "small", DIM, maxw=r.w - S(44))
                y += S(30)

    def draw_sheet_rdash(self, sh):
        """Repeater / room management: dashboard, controls and console, after logging in."""
        S = self.S
        e = self.e
        ct = sh["ct"]
        pk = ct.get("public_key", "")
        v = e.rdash_view(pk)
        kind = self.node_type(ct).capitalize()
        who = ("admin" if v["admin"] else "guest") if v["login"] else "not logged in"
        r = self.sheet_frame(1740, 1010, BLUE, e.cname(ct),
                             f"{kind}  ·  {e.route_text(ct) or 'no route yet'}  ·  key {pk[:6].upper()}  ·  {who}")
        # tabs + refresh
        tx = r.x + S(32)
        ty = r.y + S(104)
        for t, lab in (("dash", "Dashboard"), ("ctl", "Controls"), ("cli", "Console")):
            on = sh["tab"] == t
            self.button((tx, ty, S(230), S(58)), ("● " if on else "") + lab, ("rtab", t), CYAN if on else DIM)
            tx += S(246)
        busy = v["busy"] or any(g["state"] == "reading" for g in v["groups"])
        ago = f"updated {core.ago(v['ts'])}" if v.get("ts") and hasattr(core, "ago") else \
            ("updated " + core.hm(v["ts"]) if v.get("ts") else "")
        self.text("Reading from the node..." if busy else (v.get("err") or ago), (tx + S(10), ty + S(29)), "small",
                  AMBER if busy or v.get("err") else FAINT, "midleft", maxw=S(520))
        self.button((r.right - S(32) - S(210), ty, S(210), S(58)), "↻ Refresh", ("rrefresh",), CYAN,
                    e.connected and not busy)
        y = ty + S(80)
        if not v["login"]:                              # login strip
            self.text("Log in", (r.x + S(34), y + S(29)), "bodyb", TEXT, "midleft")
            saved = pk in e.logins()
            self.field((r.x + S(150), y, S(560), S(58)), sh.get("pwd", ""), sh.get("focus") == "pwd",
                       "admin password, blank = guest" + (" (or the saved one)" if saved else ""), True,
                       ("rfocus", "pwd"))
            self.button((r.x + S(726), y, S(200), S(58)), "Log in", ("rlogin",), GREEN, e.connected)
            self.button((r.x + S(942), y, S(300), S(58)), ("☑" if sh.get("remember") else "☐") + " Remember it",
                        ("tremember",), DIM)
            self.text("Admin unlocks settings and commands.", (r.x + S(1262), y + S(29)), "small", FAINT,
                      "midleft", maxw=r.right - S(32) - (r.x + S(1262)))
            y += S(80)
        body = pygame.Rect(r.x + S(32), y, r.w - S(64), r.bottom - S(32) - y)
        getattr(self, "rdash_" + sh["tab"])(sh, v, body, pk)

    def rdash_dash(self, sh, v, b, pk):
        S = self.S
        e = self.e
        # info strip
        strip = self.panel((b.x, b.y, b.w, S(104)), PURPLE)
        cells = [("Firmware", v["ver"]), ("Clock", v["clock"]),
                 ("Voltage", f"{v['bat_v']:.2f} V" if v["bat_v"] is not None else None), ("Uptime", v["uptime"])]
        cw = strip.w // 4
        for i, (lab, val) in enumerate(cells):
            cx = strip.x + i * cw + cw // 2
            self.text(lab, (cx, strip.y + S(20)), "small", FAINT, "midtop")
            self.text(val or "—", (cx, strip.y + S(50)), "bodyb", TEXT, "midtop", maxw=cw - S(30))
            if i:
                pygame.draw.line(self.scr, (*DIM, 90), (strip.x + i * cw, strip.y + S(16)),
                                 (strip.x + i * cw, strip.bottom - S(16)))
        # action tiles
        ty = strip.bottom + S(18)
        tiles = [("Advert", ("rcmd", "advert"), CYAN), ("Zero-hop advert", ("rcmd", "zerohop"), CYAN),
                 ("Neighbours", ("rtool", "neighbours"), AMBER), ("Sync clock", ("rcmd", "clock"), CYAN),
                 ("Ping", ("rtool", "ping"), BLUE), ("Trace", ("rtool", "trace"), BLUE),
                 ("Reboot", ("rcmd", "reboot"), RED)]
        tw = (b.w - S(14) * (len(tiles) - 1)) // len(tiles)
        for i, (lab, act, col) in enumerate(tiles):
            self.button((b.x + i * (tw + S(14)), ty, tw, S(70)), lab, act, col, e.connected)
        # cards
        cy = ty + S(90)
        cw = (b.w - 2 * S(18)) // 3
        ch = (b.bottom - cy - S(18)) // 2
        f = lambda x, u="": "—" if x is None else f"{x}{u}"  # noqa: E731
        num = lambda x: "—" if x is None else f"{x:,}"  # noqa: E731
        radio_big = f"{v['freq']} MHz" if v["freq"] else None
        snr_col = GREEN if (v["they_hear"] or -99) >= 5 else AMBER if (v["they_hear"] or -99) >= -5 else RED
        nb = e.rdash_of(pk).get("neighbours") or []
        best = ", ".join(e.hop_name(n.get("pubkey", "")[:8]) for n in nb[:2])
        cards = [
            (GREEN, "Battery", f"{v['bat_v']:.2f} V" if v["bat_v"] is not None else None,
             [f"Uptime {v['uptime']}" if v["uptime"] else "Press Refresh after logging in",
              "This board doesn't report its battery" if v["bat_v"] == 0 else None], None),
            (AMBER, "Radio", radio_big,
             [f"SF{v['sf']}  ·  {v['bw']} kHz  ·  CR{v['cr']}" if v["sf"] else None,
              f"TX power {v['tx']} dBm" if v["tx"] else None,
              ("Repeating on" if v["repeat"] == "on" else "Repeating OFF" if v["repeat"] else None)
              and (("Repeating on" if v["repeat"] == "on" else "Repeating OFF") +
                   (f"  ·  max {v['flood_max']} hops" if v["flood_max"] else ""))], None),
            (CYAN, "Signal", f"{v['they_hear']} dB" if v["they_hear"] is not None else None,
             [f"It last heard a packet at SNR {v['they_hear']} dB" if v["they_hear"] is not None else None,
              f"You hear it at {v['you_hear']} dB" if v["you_hear"] is not None else None,
              f"Last RSSI {v['rssi']} dBm  ·  noise {v['noise']} dBm" if v["rssi"] is not None else None],
             snr_col if v["they_hear"] is not None else None),
            (MAGENTA, "Packets", f"↓ {num(v['rx'])}" if v["rx"] is not None else None,
             [f"↑ {num(v['txd'])} sent" if v["txd"] is not None else None,
              f"Airtime {v['airtime_min'] // 60}h {v['airtime_min'] % 60}m" if v["airtime_min"] is not None else None,
              f"Channel use {v['chan_use']}%" if v["chan_use"] is not None else None], None),
            (AMBER, "Neighbours", f(v["neighbours"]),
             [f"Best SNR {v['best_nb']} dB" if v["best_nb"] is not None else "Tap Neighbours to ask",
              best or None], None),
            (BLUE, "Duplicates", num(v["dups"]) if v["dups"] is not None else None,
             [f"Direct {num(v['dups_direct'])}  ·  flood {num(v['dups_flood'])}" if v["dups"] is not None else None,
              f"Queue full {num(v['full_evts'])} times  ·  TX queue {v['queue']}" if v["dups"] is not None else None],
             None),
        ]
        for i, (col, title, big, lines, bc) in enumerate(cards):
            x = b.x + (i % 3) * (cw + S(18))
            yy = cy + (i // 3) * (ch + S(18))
            self.rcard((x, yy, cw, ch), col, title, big, lines, bc)

    def rdash_ctl(self, sh, v, b, pk):
        S = self.S
        e = self.e
        d = e.rdash_of(pk)
        sett = d["settings"]
        lw = S(600)
        # TX power
        tp = self.panel((b.x, b.y, lw, S(196)), AMBER)
        cur = sh["edit"].get("tx", sett.get("tx"))
        try:
            mw = f"≈ {round(10 ** (float(cur) / 10))} mW"
        except (TypeError, ValueError):
            mw = "read it with Refresh"
        self.text("TX POWER", (tp.x + S(22), tp.y + S(18)), "head", AMBER)
        self.text(f"{cur} dBm" if cur not in (None, "") else "—", (tp.x + S(22), tp.y + S(46)), "big", TEXT)
        self.text(mw, (tp.x + S(24), tp.y + S(112)), "small", DIM)
        bx = tp.right - S(22)
        self.button((bx - S(150), tp.y + S(126), S(150), S(52)), "Set",
                    ("rset", "tx", sh["edit"].get("tx")), GREEN, e.connected and "tx" in sh["edit"])
        self.button((bx - S(150) - S(16) - S(70), tp.y + S(126), S(70), S(52)), "+", ("radj", "tx", 1, 1, 30), CYAN)
        self.button((bx - S(150) - S(32) - S(140), tp.y + S(126), S(70), S(52)), "−", ("radj", "tx", -1, 1, 30), CYAN)
        # groups
        gy = tp.bottom + S(16)
        gh = (b.bottom - gy - S(12) * (len(v["groups"]) - 1)) // len(v["groups"])
        for g in v["groups"]:
            sel = sh["grp"] == g["id"]
            st = g["state"]
            sub = {"reading": "Reading...", "failed": "No answer - log in as admin"}.get(
                st, (f"{sum(1 for i in g['items'] if i['value'] is not None)} of {len(g['items'])} read"
                     if st == "read" else f"Tap to read {len(g['items'])} settings"))
            r = self.panel((b.x, gy, lw, gh), CYAN if sel else PURPLE, hi=sel)
            self.text(g["label"], (r.x + S(22), r.y + gh // 2 - S(2)), "bodyb", TEXT, "bottomleft")
            self.text(sub, (r.x + S(22), r.y + gh // 2 + S(4)), "small", AMBER if st == "failed" else DIM)
            self.text("›", (r.right - S(24), r.centery), "title", CYAN if sel else DIM, "midright")
            self.hits.append((r, ("rgrp", g["id"])))
            gy += gh + S(12)
        # selected group's settings
        rx = b.x + lw + S(24)
        rw = b.right - rx
        g = next(g for g in v["groups"] if g["id"] == sh["grp"])
        self.text(g["label"].upper() + "  ·  " + g["sub"], (rx, b.y + S(4)), "head", CYAN, maxw=rw)
        y = b.y + S(40)
        rowh = S(76)
        for it in g["items"]:
            key, val = it["key"], it["value"]
            self.text(it["label"], (rx, y + S(8)), "body", TEXT, maxw=S(420))
            self.text(key, (rx, y + S(40)), "tiny", FAINT)
            cx = rx + S(450)
            if g["state"] != "read":
                self.text("…" if g["state"] == "reading" else "—", (cx, y + S(20)), "body", FAINT)
            elif val is None:
                self.text("not on this firmware", (cx, y + S(20)), "small", FAINT)
            elif it["kind"] == "onoff":
                on = str(val).lower() in ("on", "1", "true")
                self.button((cx, y + S(6), S(160), S(54)), "On" if on else "Off",
                            ("rset", key, "off" if on else "on"), GREEN if on else DIM, e.connected)
            elif it["kind"] == "choice":
                ox = cx
                for opt in it["extra"]:
                    cur_on = str(val) == opt
                    w = max(S(90), self.f["bodyb"].width(opt) + S(36))
                    self.button((ox, y + S(6), w, S(54)), opt, ("rset", key, opt), CYAN if cur_on else DIM,
                                e.connected and not cur_on)
                    ox += w + S(10)
            elif it["kind"] == "num":
                lo, hi, step, unit = it["extra"]
                pend = sh["edit"].get(key)
                shown = pend if pend is not None else val
                self.button((cx, y + S(6), S(64), S(54)), "−", ("radj", key, -step, lo, hi), CYAN)
                self.text(f"{shown} {unit}".strip(), (cx + S(150), y + S(33)), "bodyb", AMBER if pend is not None
                          else TEXT, "center", maxw=S(150))
                self.button((cx + S(236), y + S(6), S(64), S(54)), "+", ("radj", key, step, lo, hi), CYAN)
                if pend is not None:
                    self.button((cx + S(316), y + S(6), S(120), S(54)), "Set", ("rset", key, pend), GREEN,
                                e.connected)
            else:
                foc = sh.get("focus") == "txt:" + key
                self.field((cx, y + S(6), rw - S(450) - S(140), S(54)),
                           str(sh["edit"].get(key, val) if foc or key in sh["edit"] else val), foc, "(blank)",
                           False, ("rfocus", "txt:" + key))
                self.button((rx + rw - S(124), y + S(6), S(124), S(54)), "Set",
                            ("rset", key, sh["edit"].get(key, val)), GREEN, e.connected and key in sh["edit"])
            y += rowh
        # commands
        cmds = [c for c in v["cmds"] if c["id"] not in ("advert", "reboot")]
        cols = 4
        rows = (len(cmds) + cols - 1) // cols
        cbw = (rw - S(14) * (cols - 1)) // cols
        cy0 = b.bottom - rows * S(66) - (rows - 1) * S(12)
        self.text("COMMANDS", (rx, cy0 - S(34)), "head", CYAN)
        for i, c in enumerate(cmds):
            self.button((rx + (i % cols) * (cbw + S(14)), cy0 + (i // cols) * S(78), cbw, S(66)), c["label"],
                        ("rcmd", c["id"]), RED if c["confirm"] else CYAN, e.connected)

    def rdash_cli(self, sh, v, b, pk):
        S = self.S
        e = self.e
        out = pygame.Rect(b.x, b.y, b.w, b.h - S(86))
        pygame.draw.rect(self.scr, INK, out, border_radius=S(12))
        lh = S(32)
        rows = []
        for ln in e.tool_lines(pk):
            col = {"ok": GREEN, "err": RED, "cmd": CYAN, "reply": TEXT}.get(ln["kind"], DIM)
            for w in self.wrap(f"{core.hm(ln['ts'])}  {ln['text']}", "small", out.w - S(32)):
                rows.append((w, col))
        rows = rows[-max(1, (out.h - S(20)) // lh):]
        if not rows:
            rows = [("Type a repeater command below - ver, clock, neighbors, get radio, get tx, set tx 20, "
                     "advert ... Replies show up here.", FAINT)]
        ty = out.y + S(12)
        for w, col in rows:
            self.text(w, (out.x + S(16), ty), "small", col, maxw=out.w - S(32))
            ty += lh
        cy = b.bottom - S(66)
        self.field((b.x, cy, b.w - S(220), S(66)), sh.get("cmd", ""), sh.get("focus") == "cmd",
                   "command, e.g.  ver   get tx   set flood.max 32   neighbors   (Enter sends)", False, ("rfocus", "cmd"))
        self.button((b.right - S(200), cy, S(200), S(66)), "Send", ("rsend",), MAGENTA,
                    e.connected and bool(sh.get("cmd", "").strip()))

    def draw_sheet_packets(self, sh):
        """Live packet monitor: everything the radio hears, newest first, with channel-use stats."""
        S = self.S
        e = self.e
        st = e.packet_stats(600)
        types = "  ".join(f"{e.PKT_NAMES.get(k, k.lower())} {v}" for k, v in
                          sorted(st["by_type"].items(), key=lambda kv: -kv[1]))
        r = self.sheet_frame(1700, 1000, BLUE, "Packet monitor",
                             f"last 10 min: {st['count']} packets  ·  {st['per_min']}/min  ·  flood {st['flood']}  "
                             f"direct {st['direct']}" + (f"  ·  avg SNR {st['snr_avg']} dB" if st["snr_avg"] is not None
                                                        else ""))
        self.text(types or "Nothing heard yet - packets show up here as the radio hears them.",
                  (r.x + S(34), r.y + S(100)), "small", CYAN, maxw=r.w - S(68))
        cols = [("Time", 0), ("Type", 130), ("Route", 330), ("Hops / path", 470), ("SNR", 980), ("RSSI", 1080),
                ("Size", 1180), ("Detail", 1270)]
        hy = r.y + S(144)
        for lab, cx in cols:
            self.text(lab, (r.x + S(34) + S(cx), hy), "tiny", FAINT)
        pk = list(e.packets)[::-1]
        start = min(sh.get("scroll", 0), max(0, len(pk) - 1))
        sh["scroll"] = start
        y = hy + S(34)
        rowh = S(36)
        n = (r.bottom - S(40) - y) // rowh
        for p in pk[start:start + n]:
            route = "flood" if "FLOOD" in p["route"] else "direct" if "DIRECT" in p["route"] else p["route"].lower()
            path = " › ".join(e.hop_name(h, "relay") for h in p["hops"][:6]) + (" …" if len(p["hops"]) > 6 else "")
            det = p.get("who") or ((f"#{p['chan']}: " if p.get("chan") else "") + (p.get("text") or "")) or ""
            vals = [core.hm(p["ts"]), e.PKT_NAMES.get(p["type"], p["type"].lower()), route,
                    (f"{len(p['hops'])}: {path}" if p["hops"] else "0"),
                    f"{p['snr']}" if p.get("snr") is not None else "-", f"{p['rssi']}" if p.get("rssi") is not None
                    else "-", f"{p.get('len') or '-'}", det]
            for (lab, cx), v, w in zip(cols, vals, [120, 190, 130, 500, 90, 90, 80, 400]):
                self.text(str(v), (r.x + S(34) + S(cx), y), "small",
                          AMBER if lab == "Type" and p["type"] in ("ADVERT",) else TEXT if lab != "Hops / path" else DIM,
                          maxw=S(w))
            y += rowh
        if len(pk) > n:
            self.text(f"↑↓ / PgUp PgDn to scroll  ·  {start + 1}-{min(len(pk), start + n)} of {len(pk)}",
                      (r.right - S(34), r.bottom - S(34)), "tiny", FAINT, "bottomright")

    # -------------------------------------------------- performance panel
    PERF_DEFAULT = {"perf_tags": "on", "perf_relaxed": "off", "perf_lowmem": "off", "perf_hud": "off"}

    def pcfg(self, k):
        if SKIN == "minimal" and k in ("perf_zoomanim", "perf_lowmem"):
            return "on" if k == "perf_lowmem" else "off"
        if k == "perf_lowmem" and k not in core.CFG and self.small_pi():
            return "on"
        return str(core.CFG.get(k, self.PERF_DEFAULT.get(k, "on"))).strip().lower()

    def small_pi(self):
        """A board with 1 GB of memory or less (Pi 3, Zero 2, Pi 400 with 4 GB is not small): start lighter."""
        if not hasattr(self, "_small"):
            try:
                self._small = int(open("/proc/meminfo").read().split("MemTotal:")[1].split()[0]) < 1_200_000
            except Exception:
                self._small = False
        return self._small


    def pf(self):
        """Live performance counters (CPU, memory, frame rate, and what the optional features cost)."""
        pf = self.__dict__.get("_pf")
        if pf is None:
            pf = self._pf = {"t": time.time(), "ct": self.cpu_ticks(), "dc": 0, "cpu": 0.0, "fps": 0.0, "rss": 0,
                             "pi_used": 0, "pi_total": 0, "acc": {}, "cost": {}, "saved": {}, "cache_t": 0,
                             "cache_mb": 0.0}
            for name, meth in (("tags", "place_node_labels"), ("graph", "home_signal")):
                orig = getattr(self, meth)

                def mk(name, orig):
                    def w(*a, **k):
                        t0 = time.perf_counter()
                        try:
                            return orig(*a, **k)
                        finally:
                            acc = self._pf["acc"]
                            acc[name] = acc.get(name, 0) + (time.perf_counter() - t0) * 1000
                    return w
                setattr(self, meth, mk(name, orig))
        return pf

    @staticmethod
    def cpu_ticks():
        try:
            f = open("/proc/self/stat").read().rsplit(")", 1)[1].split()
            return int(f[11]) + int(f[12])
        except (OSError, IndexError, ValueError):
            return 0

    def perf_tick(self):
        """Once a second: CPU %, memory, frames per second, and each feature's share of one core."""
        pf = self.pf()
        now = time.time()
        dt = now - pf["t"]
        if dt < 1:
            return
        ticks = self.cpu_ticks()
        pf["cpu"] = max(0.0, (ticks - pf["ct"]) / os.sysconf("SC_CLK_TCK") / dt * 100)
        frames = getattr(self, "draw_count", 0)
        pf["fps"] = (frames - pf["dc"]) / dt
        pf["dc"], pf["ct"], pf["t"] = frames, ticks, now
        for name in ("tags", "graph", "draw"):
            c = pf["acc"].get(name, 0) / dt / 10          # ms per second -> % of one core
            pf["cost"][name] = c
            if c >= 0.3:
                pf["saved"][name] = c
        pf["acc"] = {}
        try:
            pf["rss"] = int(open("/proc/self/status").read().split("VmRSS:")[1].split()[0]) // 1024
            mi = open("/proc/meminfo").read()
            pf["pi_total"] = int(mi.split("MemTotal:")[1].split()[0]) // 1024
            pf["pi_used"] = pf["pi_total"] - int(mi.split("MemAvailable:")[1].split()[0]) // 1024
        except (OSError, IndexError, ValueError):
            pass

    def cache_mb(self):
        """Memory held by the picture caches (map tiles and drawn panels), counted at most once a second."""
        pf = self.pf()
        if time.time() - pf["cache_t"] < 1:
            return pf["cache_mb"]
        pf["cache_t"] = time.time()
        b = getattr(self, "_pc_bytes", 0)
        try:
            for s in list(self.tiles.mem.values()):
                if isinstance(s, pygame.Surface):
                    b += s.get_width() * s.get_height() * s.get_bytesize()
            for v in list(self.tiles.vmem.values()):
                s = v[0] if isinstance(v, tuple) else v
                if isinstance(s, pygame.Surface):
                    b += s.get_width() * s.get_height() * s.get_bytesize()
        except (RuntimeError, AttributeError):
            pass
        pf["cache_mb"] = b / 1048576
        return pf["cache_mb"]

    def clear_caches(self):
        self.tiles.mem.clear()
        self.tiles.vmem.clear()
        self.panel_cache.clear()
        self._pc_bytes = 0
        self.__dict__.pop("_tagcache", None)
        self.__dict__.pop("_sg", None)
        import gc
        gc.collect()
        self.pf()["cache_t"] = 0
        self.e.dirty = True

    def apply_perf(self):
        low = self.pcfg("perf_lowmem") == "on"
        self.tiles.cap_m, self.tiles.cap_v = (50, 70) if low else (160, 220)
        self.PANEL_CACHE_MB = 14 if low else 48
        if low:
            self.clear_caches()
        self.e.dirty = True

    def draw_hud(self):
        self.hud_rect = None
        if self.pcfg("perf_hud") != "on":
            return
        S = self.S
        pf = self.pf()
        w = self.f["small"].width("CPU 100%   App 1000 MB   Pi 3999/3999 MB   60 fps") + S(28)
        r = pygame.Rect(self.W - w - S(16), self.H - S(46), w, S(34))
        pygame.draw.rect(self.scr, (0, 0, 0), r, border_radius=S(8))
        pygame.draw.rect(self.scr, GREEN, r, 1, border_radius=S(8))
        self.text(f"CPU {pf['cpu']:.0f}%   App {pf['rss']} MB   Pi {pf['pi_used']}/{pf['pi_total']} MB   "
                  f"{pf['fps']:.0f} fps", (r.x + S(14), r.centery), "small", GREEN, "midleft")
        self.hud_rect = r

    def perf_meter(self, rect, label, val, frac, col):
        S = self.S
        pygame.draw.rect(self.scr, INK, rect, border_radius=S(10))
        pygame.draw.rect(self.scr, TILE_EDGE, rect, 1, border_radius=S(10))
        self.text(label, (rect.x + S(16), rect.y + S(10)), "small", DIM)
        self.text(val, (rect.x + S(16), rect.y + S(36)), "title", col)
        bar = pygame.Rect(rect.x + S(16), rect.bottom - S(18), rect.w - S(32), S(8))
        pygame.draw.rect(self.scr, TILE_EDGE, bar, border_radius=S(4))
        pygame.draw.rect(self.scr, col, (bar.x, bar.y, int(bar.w * max(0.0, min(1.0, frac))), bar.h), border_radius=S(4))

    def top_start(self):
        """Runs `top` in the background while its window is open (it takes about a second per sample)."""
        if getattr(self, "_top_thread", None) and self._top_thread.is_alive():
            return
        import threading

        def loop():
            while self.sheet and self.sheet.get("kind") == "top" and self.running:
                try:
                    out = subprocess.run(["top", "-b", "-n", "2", "-d", "1", "-w", "160", "-o", "%CPU"],
                                         capture_output=True, text=True, timeout=15,
                                         env=dict(os.environ, LC_ALL="C", COLUMNS="160")).stdout
                    frames = out.split("\ntop - ")
                    last = frames[-1] if len(frames) > 1 else out
                    self.top_lines = [ln.rstrip() for ln in (("top - " + last) if len(frames) > 1 else last).splitlines()]
                except Exception as ex:
                    self.top_lines = [f"top isn't available here ({ex})"]
                time.sleep(1)
        self.top_lines = getattr(self, "top_lines", None) or ["Reading the process list..."]
        self._top_thread = threading.Thread(target=loop, daemon=True)
        self._top_thread.start()

    def draw_sheet_top(self, sh):
        S = self.S
        r = self.sheet_frame(1500, 980, AMBER, "Processes",
                             "What the Pi is running right now (the same as the top command). Updates every couple of seconds.")
        lines = list(getattr(self, "top_lines", None) or ["Reading the process list..."])
        y, lh = r.y + S(108), S(27)
        maxw = r.w - S(64)
        rows = 0
        for i, ln in enumerate(lines):
            if y + lh > r.bottom - S(24):
                break
            if i < 5:                                    # the summary block at the top of top
                col = TEXT
            elif ln.strip().startswith("PID"):           # the column headings
                col = CYAN
                pygame.draw.line(self.scr, (*CYAN, 90), (r.x + S(32), y + lh - 2), (r.right - S(32), y + lh - 2), 1)
            elif not ln.strip():
                y += S(10)
                continue
            else:
                cols = ln.split()
                try:
                    cpu = float(cols[8].replace(",", "."))
                except (IndexError, ValueError):
                    cpu = 0
                col = RED if cpu >= 80 else AMBER if cpu >= 30 else TEXT if cpu >= 1 else DIM
                rows += 1
            self.text(ln, (r.x + S(32), y), "mono", col, maxw=maxw)
            y += lh

    def draw_sheet_perf(self, sh):
        S = self.S
        pf = self.pf()
        r = self.sheet_frame(1500, 980, GREEN, "Performance",
                             "Switch things off to see what they cost. Numbers update every second.")
        mw = (r.w - S(64) - 3 * S(16)) // 4
        y = r.y + S(110)
        pct = pf["cpu"]
        self.perf_meter(pygame.Rect(r.x + S(32), y, mw, S(104)), "MeshHop CPU (100% = one core)", f"{pct:.0f}%",
                        pct / 100, GREEN if pct < 40 else AMBER if pct < 80 else RED)
        self.perf_meter(pygame.Rect(r.x + S(32) + (mw + S(16)), y, mw, S(104)), "MeshHop memory",
                        f"{pf['rss']} MB", pf["rss"] / max(1, pf["pi_total"]), CYAN)
        self.perf_meter(pygame.Rect(r.x + S(32) + 2 * (mw + S(16)), y, mw, S(104)), "Whole Pi memory",
                        f"{pf['pi_used']} / {pf['pi_total']} MB", pf["pi_used"] / max(1, pf["pi_total"]), BLUE)
        self.perf_meter(pygame.Rect(r.x + S(32) + 3 * (mw + S(16)), y, mw, S(104)), "Screen updates per second",
                        f"{pf['fps']:.0f}", pf["fps"] / 40, PURPLE)
        y += S(130)
        cost, saved = pf["cost"], pf["saved"]

        def right(name, on, per_core=True):
            if on:
                c = cost.get(name, 0)
                return (f"uses about {c:.0f}% CPU" if c >= 0.5 else "uses almost nothing right now"), TEXT
            c = saved.get(name)
            return (f"saving about {c:.0f}% CPU", GREEN) if c else ("switched off", DIM)

        rows = [
            ("perf_tags", "Name tags on the map",
             "Placing the little name labels is the heaviest part of the map. Off: dots only.", "tags"),
            ("perf_relaxed", "Relaxed redraw",
             "Redraw quiet screens once a second instead of twice. Slightly slower to show changes.", None),
            ("perf_lowmem", "Low-memory mode",
             "Smaller picture caches for map tiles and drawn panels. Maps may reload a little more often.", None),
            ("perf_hud", "Live meter on screen",
             "A small CPU / memory read-out in the corner, so you can watch it while using other screens.", None),
        ]
        rh = S(104)
        for key, title, desc, name in rows:
            on = self.pcfg(key) == "on"
            self.button((r.x + S(32), y + S(8), S(130), S(66)), "ON" if on else "OFF", ("perf_toggle", key),
                        GREEN if on else DIM)
            self.text(title, (r.x + S(190), y + S(4)), "bodyb", TEXT, maxw=r.w - S(620))
            for i, ln in enumerate(self.wrap(desc, "small", r.w - S(620))[:2]):
                self.text(ln, (r.x + S(190), y + S(40) + i * S(26)), "small", DIM)
            if name:
                txt, col = right(name, on)
            elif key == "perf_relaxed":
                d = cost.get("draw", 0)
                txt, col = (f"redraws use about {d:.0f}% CPU" + ("; half of that is saved" if on else "")), TEXT
            elif key == "perf_lowmem":
                txt, col = f"caches hold {self.cache_mb():.0f} MB now", TEXT
            else:
                txt, col = "uses about 1% CPU itself", DIM
            self.text(txt, (r.right - S(32), y + S(22)), "body", col, "topright", maxw=S(420))
            y += rh
        by = r.bottom - S(92)
        self.button((r.x + S(32), by, S(380), S(66)), "Clear picture caches now", ("perf_clear",), AMBER)
        self.text("Screen size is the biggest saver: System > Screen > 720p.", (r.x + S(430), by + S(34)), "small", DIM,
                  "midleft", maxw=r.w - S(700))
        self.button((r.right - S(250), by, S(218), S(66)), "Close", ("sheet_close",), DIM)

    # -------------------------------------------------- Wi-Fi
    def open_wifi(self):
        self.sheet = {"kind": "wifi", "nets": [], "saved_ssids": [], "page": 0, "msg": "", "busy": True,
                      "status": dict(getattr(self.e, "wifi", None) or {})}
        self.wifi_scan()

    def wifi_scan(self):
        sh = self.sheet
        if core.offline_mode():
            sh["busy"], sh["nets"] = False, []
            sh["msg"] = "Offline mode is on, so Wi-Fi is switched off. Turn offline mode off (System screen) to use Wi-Fi."
            self.e.dirty = True
            return
        sh["busy"], sh["msg"] = True, "Looking for networks..."
        self.e.dirty = True

        async def go():
            st = await self.e.wifi_cmd("status")
            if st.get("ok"):
                sh["status"] = st
            r = await self.e.wifi_cmd("scan")
            sh["busy"] = False
            if r.get("ok"):
                sh["nets"] = r["networks"]
                sh["saved_ssids"] = [n[len("meshterm-"):] if n.startswith("meshterm-") else n for n in r.get("saved", [])]
                sh["page"] = 0
                sh["msg"] = "" if sh["nets"] else "No networks found. Is the antenna/Wi-Fi available on this Pi?"
            else:
                sh["msg"] = r.get("error", "Couldn't scan")
            self.e.dirty = True
        asyncio.ensure_future(go())

    def draw_sheet_wifi(self, sh):
        S = self.S
        st = sh.get("status") or {}
        sub = (f"Connected to {st['ssid']}  ·  {st.get('ip', '')}" if st.get("connected") else
               "Not connected to Wi-Fi" + ("  ·  cable is connected" if st.get("ethernet") else ""))
        r = self.sheet_frame(1300, 860, CYAN, "Wi-Fi", sub)
        per = 6
        nets = sh["nets"]
        pages = max(1, (len(nets) + per - 1) // per)
        sh["page"] = min(sh.get("page", 0), pages - 1)
        y = r.y + S(110)
        for i in range(sh["page"] * per, min(len(nets), (sh["page"] + 1) * per)):
            n = nets[i]
            bars = "▂▄▆█"[min(3, n["signal"] // 25)]
            tags = ("  (secured)" if n["secure"] else "  (open)") + \
                   ("  · saved" if n["ssid"] in sh["saved_ssids"] else "")
            self.button((r.x + S(32), y, r.w - S(64), S(78)),
                        ("● " if n.get("inuse") else "") + f"{n['ssid']}   {bars} {n['signal']}%" + tags,
                        ("wifi_pick", i), GREEN if n.get("inuse") else CYAN, not sh["busy"])
            y += S(88)
        if not nets and sh["busy"]:
            self.text(sh["msg"], (r.x + S(36), y), "body", CYAN)
        elif sh["msg"]:
            self.text(sh["msg"], (r.x + S(36), r.bottom - S(150)), "body", AMBER, maxw=r.w - S(72))
        if sh.get("test"):
            self.text(sh["test"][0], (r.x + S(36), r.bottom - S(150)), "bodyb", sh["test"][1], maxw=r.w - S(72))
        by = r.bottom - S(92)
        self.button((r.x + S(32), by, S(190), S(66)), "Rescan", ("wifi_scan",), BLUE, not sh["busy"])
        self.button((r.x + S(240), by, S(250), S(66)), "Hidden network", ("wifi_other",), PURPLE, not sh["busy"])
        self.button((r.x + S(506), by, S(250), S(66)), "Test internet", ("wifi_test",), GREEN)
        if pages > 1:
            self.button((r.x + S(772), by, S(70), S(66)), "▲", ("wifi_page", -1), DIM, sh["page"] > 0)
            self.button((r.x + S(850), by, S(70), S(66)), "▼", ("wifi_page", 1), DIM, sh["page"] < pages - 1)
            self.text(f"{sh['page'] + 1}/{pages}", (r.x + S(930), by + S(33)), "body", DIM, "midleft")
        self.button((r.right - S(250), by, S(218), S(66)), "Close", ("sheet_close",), DIM)

    def open_wifi_join(self, ssid, secure, hidden, saved=False):
        F = lambda key, label, typ, value, **kw: dict(key=key, label=label, type=typ, value=value, **kw)  # noqa: E731
        fields = []
        if hidden:
            fields.append(F("ssid", "Network name", "text", "", maxlen=32, pos=(0, 0), wide=True))
        fields.append(F("psk", "Password", "text", "", maxlen=63, secret=True, pos=(0, 1 if hidden else 0), wide=True,
                        hint=("Saved - leave empty to reconnect" if saved else
                              "8 to 63 characters; leave empty for an open network" if hidden else "Wi-Fi password")))
        self.sheet = {
            "kind": "form", "title": "Join " + (ssid or "a hidden network"), "focus": 0, "msg": "", "busy": False,
            "save": self.save_wifi, "size": (1240, 620), "accent": CYAN, "save_label": "Connect" if saved else "Join",
            "ssid": ssid,
            "secure": secure, "hidden": hidden, "fields": fields,
            "sub": "The password is stored only on this Pi.",
        }
        if saved:
            self.sheet["extra"] = ("Forget this network", ("wifi_forget", ssid), RED)
        self.e.dirty = True

    def save_wifi(self):
        sh = self.sheet
        v = self.form_values()
        ssid = sh["ssid"] or v.get("ssid", "").strip()
        psk = v.get("psk", "")
        if not ssid:
            sh["msg"] = "Enter the network name"
            return
        if sh["hidden"]:
            self.wifi_join(ssid, bool(psk), psk, True, sh)
        else:
            self.wifi_join(ssid, True, psk, False, sh)

    def wifi_join(self, ssid, secure, psk, hidden, sh=None):
        if sh is None:
            sh = self.sheet
        if core.offline_mode():
            sh["msg"] = "Offline mode is on - turn it off first"
            return
        sh["busy"], sh["msg"] = True, "Connecting to " + ssid + "..."
        self.e.dirty = True

        async def go():
            self.e.wifi_msg = ""
            r = await self.e.wifi_cmd("connect", {"ssid": ssid, "psk": psk, "secure": secure, "hidden": hidden})
            sh["busy"] = False
            if r.get("ok"):
                self.e.set_status(f"Wi-Fi connected: {ssid} {r.get('ip', '')}")
                if self.sheet is sh:
                    self.sheet = None
            else:
                sh["msg"] = "Not " + "connected: " + (r.get("error") or "failed")
            self.e.dirty = True
        asyncio.ensure_future(go())

    def draw_sheet_screenres(self, sh):
        """Screen resolution: 720p draws less than half the pixels of 1080p - much lighter on a Pi 3."""
        S = self.S
        cur = self.e.screen_mode()
        r = self.sheet_frame(1100, 700, BLUE, "Screen resolution", f"now: {self.W}×{self.H}")
        opts = [("auto", "Auto", "Whatever the monitor asks for (usually 1080p)"),
                ("1080", "1080p", "1920×1080 - sharpest text"),
                ("720", "720p", "1280×720 - less than half the pixels: faster and uses less memory. Best for a Pi 3")]
        y = r.y + S(110)
        for k, lab, sub in opts:
            self.button((r.x + S(32), y, S(240), S(84)), ("● " if k == cur else "") + lab,
                        ("scrres_set", k), GREEN if k == cur else BLUE)
            for i, line in enumerate(self.wrap(sub, "body", r.w - S(330))[:2]):
                self.text(line, (r.x + S(300), y + S(12) + i * S(32)), "body", TEXT if k == cur else DIM)
            y += S(110)
        self.text("Changing it restarts the Pi. Everything stays the same size on screen; 720p text is a little "
                  "softer because the monitor stretches it.", (r.x + S(34), y + S(4)), "small", DIM, maxw=r.w - S(68))
        self.button((r.right - S(260), r.bottom - S(96), S(228), S(66)), "Cancel", ("sheet_close",), DIM)

    def draw_sheet_sounds(self, sh):
        """Pick the sound for one chat, or the default for all direct messages / all channels."""
        S = self.S
        e = self.e
        kind = sh["ckind"]
        allname = "All direct messages" if kind == "dm" else "All channels"
        r = self.sheet_frame(1500, 1000, MAGENTA, "Message sound", sh.get("label", "") +
                             "  ·  tap a sound to hear it and pick it")
        tabs = [("chat", "This chat"), ("all", allname)]
        x, y = r.x + S(32), r.y + S(110)
        for t, lab in tabs:
            w = S(300) if t == "chat" else S(380)
            self.button((x, y, w, S(60)), lab, ("snd_tab", t), MAGENTA if sh["tab"] == t else DIM)
            x += w + S(16)
        if sh["tab"] == "chat":
            cur = e.chat_sounds().get(sh["key"], "")
            items = [("", "Default (" + core.SOUND_NAMES[e.default_sound(kind)] + ")")]
        else:
            cur = e.default_sound(kind)
            items = []
        items += [(k, n) for k, n, _ in core.SOUNDS]
        cols = 5
        gx, gy = r.x + S(32), r.y + S(196)
        cw = (r.w - S(64) - (cols - 1) * S(14)) // cols
        for i, (k, n) in enumerate(items):
            bx = gx + (i % cols) * (cw + S(14))
            by = gy + (i // cols) * S(80)
            self.button((bx, by, cw, S(66)), ("● " if k == cur else "") + n, ("snd_pick", k),
                        GREEN if k == cur else CYAN if k else PURPLE)
        rows = (len(items) + cols - 1) // cols
        y = gy + rows * S(80) + S(6)
        note = ("Sounds are off for the whole Pi (Settings).  " if not e.sound_on() else "") + \
               ("This chat is muted - it won't make any sound." if e.is_muted(sh["key"]) else
                "Sounds play through the monitor's speakers.")
        self.text(note, (r.x + S(34), y), "small", AMBER if (not e.sound_on() or e.is_muted(sh["key"])) else DIM,
                  maxw=r.w - S(68))
        muted = e.is_muted(sh["key"])
        self.button((r.x + S(32), r.bottom - S(100), S(320), S(70)), "🔕 Unmute chat" if muted else "🔕 Mute chat",
                    ("mute", sh["key"]), AMBER if muted else DIM)
        noc = e.is_nocount(sh["key"])
        self.button((r.x + S(372), r.bottom - S(100), S(380), S(70)),
                    "Unread count: off" if noc else "Unread count: on", ("nocount", sh["key"]),
                    AMBER if noc else DIM)
        self.button((r.right - S(300), r.bottom - S(100), S(268), S(70)), "Done", ("sheet_close",), DIM)

    def draw_sheet_rcopts(self, sh):
        """RC'd options for one direct chat, each with what it does; airtime warning at the bottom."""
        S = self.S
        e = self.e
        key = sh["key"]
        r = self.sheet_frame(1240, 1000, GREEN, "RC'd in this chat", sh.get("label", "") +
                             "  ·  only on this Pi")
        x, y = r.x + S(32), r.y + S(112)
        bw, tw = S(400), r.w - S(64) - S(400) - S(28)
        arc = e.auto_rc == key
        conf, show = e.rc_opt(key, "confirm"), e.rc_opt(key, "show")
        rows = [("Auto RC'd: on" if arc else "Auto RC'd: off", ("autorc", key), GREEN if arc else DIM, e.RC_AUTO),
                ("RC'd marks received" if conf else "RC'd = normal reply", ("rcopt", key, "confirm"),
                 GREEN if conf else AMBER, e.RC_HELP[("rc_confirm", conf)]),
                ("RC'd bubbles: shown" if show else "RC'd bubbles: hidden", ("rcopt", key, "show"),
                 AMBER if show else GREEN, e.RC_HELP[("rc_show", show)])]
        if not show:
            beep = e.rc_opt(key, "beep")
            rows.append(("RC'd sound: on" if beep else "RC'd sound: off", ("rcopt", key, "beep"),
                         GREEN if beep else DIM, e.RC_HELP[("rc_beep", beep)]))
        lh = self.f["small"].main.get_linesize()
        for lab, act_, col_, help_ in rows:
            self.button((x, y, bw, S(70)), lab, act_, col_)
            ty = y + S(4)
            for ln in self.wrap(help_, "small", tw)[:4]:
                self.text(ln, (x + bw + S(28), ty), "small", DIM)
                ty += lh
            y += max(S(70), ty - y) + S(22)
        for ln in self.wrap(e.RC_WARN, "small", r.w - S(64)):
            self.text(ln, (x, y), "small", AMBER)
            y += lh
        self.text("Tap a button to change it.", (x, r.bottom - S(78)), "small", FAINT)
        self.button((r.right - S(300), r.bottom - S(100), S(268), S(70)), "Done", ("sheet_close",), DIM)

    def draw_sheet_nodeqr(self, sh):
        """A scannable contact card for any node (not just this one)."""
        S = self.S
        e = self.e
        ct = sh["ct"]
        r = self.sheet_frame(1240, 760, CYAN, e.cname(ct), self.node_type(ct).capitalize() + "  ·  scan to add this contact")
        url = core.contact_url(ct)
        qs = self.qr_surface(url, S(520))
        qx = r.x + S(40)
        tx = qx + (qs.get_width() + S(40) if qs else 0)
        if qs:
            self.scr.blit(qs, (qx, r.y + S(110)))
        lines = ["Phone (MeshCore app):", "⋮ menu > Add Contact > Scan QR Code, then point the phone at this screen.",
                 "", "Another MeshHop:", "type /add followed by this card:"]
        y = r.y + S(116)
        for ln in lines:
            bold = ln.endswith(":") and not ln.startswith("type")
            for part in self.wrap(ln, "bodyb" if bold else "body", r.right - tx - S(40)) or [""]:
                self.text(part, (tx, y), "bodyb" if bold else "body", CYAN if bold else TEXT)
                y += S(36)
        y += S(10)
        for i in range(0, len(url), 30):
            if y > r.bottom - S(130):
                self.text("…", (tx, y), "mono", DIM)
                break
            self.text(url[i:i + 30], (tx, y), "mono", DIM)
            y += S(28)
        self.button((r.right - S(300), r.bottom - S(100), S(268), S(70)), "Close" if sh.get("from_chat") else "Back",
                    ("sheet_close",) if sh.get("from_chat") else ("node_pending" if sh.get("pending") else "node", ct), DIM)

    def draw_sheet_pairqr(self, sh):
        """A one-time code for the MeshHop phone app (valid 10 minutes)."""
        S = self.S
        r = self.sheet_frame(1240, 760, MAGENTA, "Pair the MeshHop phone app" + (" - READ ONLY" if sh.get("ro") else ""),
                             "scan this code once; it expires in 10 minutes")
        qs = self.qr_surface(sh["url"], S(520))
        qx = r.x + S(40)
        if qs:
            self.scr.blit(qs, (qx, r.y + S(110)))
        tx = qx + (qs.get_width() + S(40) if qs else 0)
        y = r.y + S(116)
        for ln in ("In the MeshHop app:", "add a Pi, then scan this code with the camera.", "",
                   "Once paired the phone can chat through this Pi from home or away.",
                   "Forget paired phones in Settings undoes it."):
            bold = ln.endswith(":")
            for part in self.wrap(ln, "bodyb" if bold else "body", r.right - tx - S(40)) or [""]:
                self.text(part, (tx, y), "bodyb" if bold else "body", CYAN if bold else TEXT)
                y += S(36)
        self.text("Code: %s  (%s)" % (sh.get("code", ""), "read-only" if sh.get("ro") else "full access"),
                  (tx, r.bottom - S(180)), "bodyb", AMBER)
        self.button((r.right - S(300), r.bottom - S(100), S(268), S(70)), "Close", ("sheet_close",), DIM)

    def draw_sheet_card(self, sh):
        S = self.S
        e = self.e
        r = self.sheet_frame(1240, 860, MAGENTA, "My contact card",
                             f"{e.node_name}  ·  let other people add you as a contact")
        uri = e.my_card
        if not uri:
            self.text("Reading the card from the radio..." if e.connected else "Radio not connected",
                      r.center, "body", DIM, "center")
            return
        info = (getattr(e.mc, "self_info", None) or {}) if e.mc else {}
        qs = self.qr_surface(core.my_contact_url(info), S(560))
        qx = r.x + S(40)
        if qs:
            self.scr.blit(qs, (qx, r.y + S(110)))
            tx = qx + qs.get_width() + S(40)
        else:
            tx = qx
        lines = ["Phone (MeshCore app):", "⋮ menu > Add Contact > Scan QR Code, then point the phone at this screen.",
                 "", "Another MeshHop:", "type /add followed by this card (it also carries your location):"]
        y = r.y + S(116)
        for ln in lines:
            bold = ln.endswith(":") and not ln.startswith("type")
            for part in self.wrap(ln, "bodyb" if bold else "body", r.right - tx - S(40)) or [""]:
                self.text(part, (tx, y), "bodyb" if bold else "body", MAGENTA if bold else TEXT)
                y += S(36)
        y += S(10)
        chunk = 30
        for i in range(0, len(uri), chunk):
            if y > r.bottom - S(130):
                self.text("…", (tx, y), "mono", DIM)
                break
            self.text(uri[i:i + chunk], (tx, y), "mono", DIM)
            y += S(28)
        wait = core.ADVERT_COOLDOWN - (time.monotonic() - e.last_advert)
        self.button((r.right - S(360), r.bottom - S(100), S(328), S(70)),
                    "Send advert" if wait <= 0 else f"Advert in {int(wait) + 1}s", ("advert",), AMBER,
                    wait <= 0 and e.connected)
        self.button((r.right - S(360), r.bottom - S(180), S(328), S(70)),
                    "Zero-hop advert" if wait <= 0 else f"Advert in {int(wait) + 1}s", ("advert0",), AMBER,
                    wait <= 0 and e.connected)

    def sheet_text(self, ch):
        sh = self.sheet
        if sh["kind"] == "form" and isinstance(sh.get("focus"), int):
            f = sh["fields"][sh["focus"]]
            if f["type"] == "text" and len(str(f["value"])) + len(ch) <= f.get("maxlen", 64):
                f["value"] = str(f["value"]) + ch
                self.form_changed(f)
        elif sh["kind"] == "add" and sh.get("focus") == "card":
            sh["text"] = (sh.get("text", "") + ch)[:600]
        elif sh["kind"] == "console":
            sh["text"] = (sh.get("text", "") + ch)[:200]
        elif sh["kind"] == "tools" and sh.get("focus") in ("cmd", "pwd"):
            f = sh["focus"]
            sh[f] = (sh.get(f, "") + ch)[:120]
        elif sh["kind"] == "rdash" and sh.get("focus"):
            f = sh["focus"]
            if f.startswith("txt:"):
                k = f[4:]
                sh["edit"][k] = (str(sh["edit"].get(k, "")) + ch)[:60]
            else:
                sh[f] = (sh.get(f, "") + ch)[:120]

    def sheet_key(self, ev):
        sh = self.sheet
        k = ev.key
        if k == pygame.K_ESCAPE:
            self.sheet = None
            return
        if sh["kind"] in ("notes", "find"):
            step = {pygame.K_UP: -1, pygame.K_DOWN: 1, pygame.K_PAGEUP: -8, pygame.K_PAGEDOWN: 8}.get(k)
            if step:
                sh["scroll"] += step * self.S(60)
            elif k == pygame.K_HOME:
                sh["scroll"] = 0
            elif k == pygame.K_END:
                sh["scroll"] = 10 ** 6
            return
        if sh["kind"] == "console":
            if k == pygame.K_BACKSPACE:
                sh["text"] = sh["text"][:-1]
            elif k in (pygame.K_RETURN, pygame.K_KP_ENTER):
                self.act(("conrun",))
            elif k == pygame.K_UP and sh["hist"]:
                sh["hi"] = max(0, sh["hi"] - 1)
                sh["text"] = sh["hist"][sh["hi"]]
            elif k == pygame.K_DOWN and sh["hist"]:
                sh["hi"] = min(len(sh["hist"]), sh["hi"] + 1)
                sh["text"] = sh["hist"][sh["hi"]] if sh["hi"] < len(sh["hist"]) else ""
            elif k == pygame.K_PAGEUP:
                sh["scroll"] += 10
            elif k == pygame.K_PAGEDOWN:
                sh["scroll"] = max(0, sh["scroll"] - 10)
            elif k == pygame.K_v and ev.mod & pygame.KMOD_CTRL:
                pass
            return
        if sh["kind"] == "form":
            fi = sh.get("focus")
            texts = [i for i, f in enumerate(sh["fields"]) if f["type"] == "text"]
            if k == pygame.K_TAB:
                if ev.mod & pygame.KMOD_SHIFT:
                    prev = [i for i in texts if fi is None or i < fi]
                    sh["focus"] = prev[-1] if prev else texts[-1]
                else:
                    nxt = [i for i in texts if fi is None or i > fi]
                    sh["focus"] = nxt[0] if nxt else texts[0]
            elif k in (pygame.K_RETURN, pygame.K_KP_ENTER):
                if not sh["busy"]:
                    sh["save"]()
            elif k == pygame.K_BACKSPACE and isinstance(fi, int):
                f = sh["fields"][fi]
                if f["type"] == "text":
                    f["value"] = str(f["value"])[:-1]
                    self.form_changed(f)
        elif sh["kind"] == "tools" and sh.get("focus") in ("cmd", "pwd"):
            f = sh["focus"]
            if k == pygame.K_BACKSPACE:
                sh[f] = sh.get(f, "")[:-1]
            elif k in (pygame.K_RETURN, pygame.K_KP_ENTER):
                self.act(("tool", "login" if f == "pwd" else "cmd"))
            elif k == pygame.K_TAB:
                sh["focus"] = "pwd" if f == "cmd" else "cmd"
        elif sh["kind"] == "rdash" and sh.get("focus"):
            f = sh["focus"]
            if k == pygame.K_BACKSPACE:
                if f.startswith("txt:"):
                    sh["edit"][f[4:]] = str(sh["edit"].get(f[4:], ""))[:-1]
                else:
                    sh[f] = sh.get(f, "")[:-1]
            elif k in (pygame.K_RETURN, pygame.K_KP_ENTER):
                if f == "pwd":
                    self.act(("rlogin",))
                elif f == "cmd":
                    self.act(("rsend",))
                elif f.startswith("txt:"):
                    self.act(("rset", f[4:], sh["edit"].get(f[4:], "")))
        elif sh["kind"] == "packets":
            step = {pygame.K_UP: -1, pygame.K_DOWN: 1, pygame.K_PAGEUP: -8, pygame.K_PAGEDOWN: 8}.get(k)
            if step:
                sh["scroll"] = max(0, sh.get("scroll", 0) + step)
        elif sh["kind"] == "add" and sh.get("focus") == "card":
            if k == pygame.K_BACKSPACE:
                sh["text"] = sh.get("text", "")[:-1]
            elif k in (pygame.K_RETURN, pygame.K_KP_ENTER):
                self.act(("import",))
            elif k == pygame.K_v and ev.mod & pygame.KMOD_CTRL:
                try:
                    clip = pygame.scrap.get_text() if pygame.scrap.get_init() else ""
                except Exception:
                    clip = ""
                if clip:
                    self.sheet_text(clip.strip())

    def sheet_act(self, a):
        """Actions from the sheets. Returns True if handled."""
        kind = a[0]
        e = self.e
        sh = self.sheet
        if kind == "sheet_close":
            self.sheet = None
            if not e.ident_busy:
                e.ident_msg, e.ident_done = "", False
        elif kind == "doom_ok":
            self.sheet = None
        elif kind == "swap":
            self.open_swap()
        elif kind == "swap_toggle" and sh:
            sh["retire"] = not sh.get("retire")
        elif kind == "swap_backup" and sh:
            asyncio.create_task(e.identity_backup(retire=bool(sh.get("retire"))))
        elif kind == "swap_restore":
            asyncio.create_task(e.identity_restore())
        elif kind == "swap_keep":
            e.identity_keep_new()
            self.sheet = None
        elif kind == "feedfull":
            dlog("ui: live feed full screen")
            self.sheet = {"kind": "feed"}
        elif kind == "console":
            mode = a[1] if len(a) > 1 else "cli"
            e.con_until = time.time() + 600
            if mode == "shell":
                if not e.sh_log:
                    e.sh_add("out", "Shell on this Pi. Commands run as the MeshHop user and stop after 20 seconds.")
                dlog("ui: shell console opened")
            elif not e.con_log:
                e.con_add("out", "MeshHop command console. Type help for the list.")
            self.sheet = {"kind": "console", "mode": mode, "text": "", "hist": e.sh_hist if mode == "shell" else [],
                          "hi": len(e.sh_hist) if mode == "shell" else 0, "scroll": 0, "focus": "cmd"}
        elif kind == "conrun" and sh and sh["kind"] == "console":
            line = sh["text"].strip()
            sh["text"], sh["scroll"] = "", 0
            if line:
                if not sh["hist"] or sh["hist"][-1] != line:
                    sh["hist"].append(line)
                sh["hi"] = len(sh["hist"])
                asyncio.create_task(e.shell_run(line) if sh.get("mode") == "shell" else e.console_run(line))
        elif kind == "settings":
            self.open_settings()
        elif kind == "focus" and sh:
            sh["focus"] = a[1]
        elif kind == "cycle" and sh:
            f = sh["fields"][a[1]]
            vals = [v for v, _ in f["choices"]]
            try:
                i = vals.index(f["value"])
            except ValueError:
                i = 0
            f["value"] = vals[(i + a[2]) % len(vals)]
            sh["focus"] = None
            self.form_changed(f)
        elif kind == "form_save" and sh:
            sh["save"]()
        elif kind == "node":
            self.sheet = {"kind": "node", "ct": a[1]}
        elif kind == "node_pending":
            self.sheet = {"kind": "node", "ct": a[1], "pending": True, "back": "add"}
        elif kind == "node_qr":
            self.sheet = {"kind": "nodeqr", "ct": a[1], "pending": bool(sh and sh.get("pending"))}
        elif kind == "node_msg":
            ct = a[1]
            pk = ct.get("public_key", "")
            cv = e.conv("dm:" + pk[:12], e.cname(ct), "dm", contact=ct)
            e.reorder()
            self.sheet = None
            self.act(("open", cv.key))
        elif kind == "node_add":
            back = sh.get("back") if sh else None
            asyncio.create_task(e.contact_add(a[1]))
            self.sheet = {"kind": "add", "text": ""} if (back == "add" or (sh and sh["kind"] == "add")) else None
        elif kind == "node_reset":
            asyncio.create_task(e.contact_reset_path(a[1]))
        elif kind == "node_share":
            asyncio.create_task(e.contact_share(a[1]))
        elif kind == "node_remove":
            self.sheet = None
            asyncio.create_task(e.contact_remove(a[1]))
        elif kind == "add_sheet":
            self.sheet = {"kind": "add", "text": "", "msg": ""}
        elif kind == "card":
            self.sheet = {"kind": "card"}
            asyncio.create_task(e.get_my_card())
        elif kind == "import" and sh:
            txt = sh.get("text", "")

            async def go():
                ok = await e.import_card(txt)
                if ok:
                    sh["text"] = ""
                sh["msg"] = e.status
                e.dirty = True
            asyncio.create_task(go())
        elif kind == "web":
            self.open_web()
        elif kind == "blsheet":
            self.open_blsheet()
        elif kind == "blsave":
            v = self.form_values()
            asyncio.create_task(e.fw_save(e.bl_job(e.BL_BOARDS[int(v["board"])])))
        elif kind == "blgo":
            fl, ports, port, boards, board = self.fl_state()
            if port:
                if port["mine"]:
                    e.fw_ack()
                asyncio.create_task(e.fw_flash(port["port"], e.bl_job(e.BL_BOARDS[int(a[1])])))
        elif kind == "nodebk":
            if len(a) > 1 and a[1] == "now":
                self.open_nodebk(e.backup_nodes())
            else:
                self.open_nodebk()
        elif kind == "away":
            sub = a[1]
            if sub == "open":
                self.sheet = {"kind": "away"}
                asyncio.create_task(e.away_cmd("status"))
            elif not e.away_busy:
                self.sheet = {"kind": "away"}
                asyncio.create_task(e.away_setup() if sub == "setup" else e.away_cmd(sub))
        elif kind == "report":
            self.open_report()
        elif kind == "request":
            self.open_request()
        elif kind == "notes":
            self.open_notes()
        elif kind == "nick_sheet":
            self.open_nick(a[1])
        elif kind == "nick_chat":
            cv = next((c for c in e.order if c.key == a[1]), None)
            ct = e.fresh_contact(cv) if cv else None
            if ct and ct.get("public_key"):
                self.open_nick(ct, back=False)
            else:
                e.set_status("That contact isn't known yet - wait for an advert")
        elif kind == "chat_qr":
            cv = next((c for c in e.order if c.key == a[1]), None)
            ct = e.fresh_contact(cv) if cv else None
            if ct and ct.get("public_key"):
                self.sheet = {"kind": "nodeqr", "ct": ct, "from_chat": True}
            else:
                e.set_status("That contact isn't known yet - wait for an advert")
        elif kind == "packets":
            self.sheet = {"kind": "packets", "scroll": 0}
        elif kind == "tools":
            ct = a[1]
            if ct.get("type") in (2, 3, 4):           # repeaters, rooms, sensors get the management dashboard
                self.sheet = {"kind": "rdash", "ct": ct, "tab": "dash", "focus": None, "cmd": "", "pwd": "",
                              "remember": True, "grp": "behavior", "edit": {}}
                asyncio.ensure_future(e.rdash_open(ct.get("public_key", "")))
            else:
                self.sheet = {"kind": "tools", "ct": ct, "focus": "cmd", "cmd": "", "pwd": "", "remember": True}
        elif kind == "rtab" and sh:
            sh["tab"] = a[1]
            sh["focus"] = "cmd" if a[1] == "cli" else None
        elif kind == "rrefresh" and sh:
            asyncio.ensure_future(e.rdash_refresh(sh["ct"].get("public_key", "")))
        elif kind == "rlogin" and sh:
            asyncio.ensure_future(e.rdash_open(sh["ct"].get("public_key", ""), sh.get("pwd") or "",
                                               sh.get("remember"), force=True))
            sh["pwd"] = ""
            sh["focus"] = None
        elif kind == "rtool" and sh:
            asyncio.ensure_future(e.node_tool(sh["ct"].get("public_key", ""), a[1]))
            if a[1] in ("ping", "trace", "telemetry"):
                sh["tab"] = "cli"
        elif kind == "rcmd" and sh:
            c = next((c for c in e.RCMDS if c[0] == a[1]), None)
            if c and c[3]:
                self.modal = ("confirm", f"{c[1]} {e.cname(sh['ct'])}?", ("rcmd!", a[1]))
            else:
                self.act(("rcmd!", a[1]))
        elif kind == "rcmd!" and sh and sh.get("kind") == "rdash":
            asyncio.ensure_future(e.rdash_cmd(sh["ct"].get("public_key", ""), a[1]))
        elif kind == "rgrp" and sh:
            sh["grp"] = a[1]
            pk = sh["ct"].get("public_key", "")
            if e.rdash_of(pk)["groups"].get(a[1]) not in ("read", "reading"):
                asyncio.ensure_future(e.rdash_group(pk, a[1]))
        elif kind == "rset" and sh:
            asyncio.ensure_future(e.rdash_set(sh["ct"].get("public_key", ""), a[1], a[2]))
            sh["edit"].pop(a[1], None)
            if sh.get("focus") == "txt:" + a[1]:
                sh["focus"] = None
        elif kind == "radj" and sh:
            key, delta, lo, hi = a[1], a[2], a[3], a[4]
            d = e.rdash_of(sh["ct"].get("public_key", ""))["settings"]
            try:
                cur = float(sh["edit"].get(key, d.get(key) or lo))
            except (TypeError, ValueError):
                cur = lo
            v = max(lo, min(hi, round(cur + delta, 2)))
            sh["edit"][key] = int(v) if float(v).is_integer() else v
        elif kind == "rfocus" and sh:
            sh["focus"] = a[1]
            if a[1] and a[1].startswith("txt:") and a[1][4:] not in sh["edit"]:
                sh["edit"][a[1][4:]] = e.rdash_of(sh["ct"].get("public_key", ""))["settings"].get(a[1][4:]) or ""
        elif kind == "rsend" and sh:
            cmd = sh.get("cmd", "").strip()
            if cmd:
                asyncio.ensure_future(e.cli(sh["ct"].get("public_key", ""), cmd))
            sh["cmd"] = ""
        elif kind == "tool" and sh:
            pk = sh["ct"].get("public_key", "")
            if a[1] == "login":
                asyncio.ensure_future(e.node_tool(pk, "login", sh.get("pwd") or None, sh.get("remember")))
                sh["pwd"] = ""
            elif a[1] == "cmd":
                asyncio.ensure_future(e.node_tool(pk, "cmd", sh.get("cmd", "")))
                sh["cmd"] = ""
            else:
                asyncio.ensure_future(e.node_tool(pk, a[1]))
        elif kind == "tfocus" and sh:
            sh["focus"] = a[1]
        elif kind == "tremember" and sh:
            sh["remember"] = not sh.get("remember")
        elif kind == "mute":
            cv = next((c for c in e.order if c.key == a[1]), None)
            e.set_status(e.toggle_mute(a[1], cv.label if cv else ""))
        elif kind == "autorc":
            e.set_status(e.set_auto_rc(a[1], e.auto_rc != a[1]))
        elif kind == "nocount":
            cv = next((c for c in e.order if c.key == a[1]), None)
            e.set_status(e.toggle_nocount(a[1], cv.label if cv else ""))
        elif kind == "rc_sheet":
            cv = next((c for c in e.order if c.key == a[1]), None)
            if cv:
                self.sheet = {"kind": "rcopts", "key": cv.key, "label": cv.label}
        elif kind == "rcopt":
            cv = next((c for c in e.order if c.key == a[1]), None)
            e.set_status(e.set_rc_opt(a[1], a[2], not e.rc_opt(a[1], a[2]), cv.label if cv else ""))
        elif kind == "snd_sheet":
            cv = next((c for c in e.order if c.key == a[1]), None)
            if cv:
                self.sheet = {"kind": "sounds", "key": cv.key, "ckind": cv.kind, "label": cv.label, "tab": "chat"}
        elif kind == "snd_tab" and sh:
            sh["tab"] = a[1]
        elif kind == "snd_pick" and sh:
            key = sh["key"] if sh["tab"] == "chat" else "_" + sh["ckind"]
            e.set_status(e.set_chat_sound(key, a[1], sh.get("label", "")))
            sid = a[1] or e.sound_for(sh["key"], sh["ckind"])
            if not e.sound_on():
                e.set_status("Message sounds are off for the whole Pi - turn them on in Settings")
            elif self.sound.preview(sid) is False:
                e.set_status("No speaker found - plug in a monitor with speakers")
        elif kind == "perf":
            self.sheet = {"kind": "perf"}
        elif kind == "top":
            self.sheet = {"kind": "top"}
            self.top_start()
        elif kind == "perf_toggle":
            k = a[1]
            core.save_override({k: "off" if self.pcfg(k) == "on" else "on"})
            self.apply_perf()
        elif kind == "perf_clear":
            self.clear_caches()
        elif kind == "wifi":
            self.open_wifi()
        elif kind == "wifi_scan" and sh:
            self.wifi_scan()
        elif kind == "wifi_test" and sh:
            sh["test"] = ("Testing the connection...", CYAN)

            async def go():
                r = await e.net_check()
                if r["ok"] and r["dns"]:
                    sh["test"] = (f"Internet works  ·  {r['ms']} ms", GREEN)
                elif r["ok"]:
                    sh["test"] = (f"Reached the internet ({r['ms']} ms) but names won't resolve - DNS problem", AMBER)
                elif not (e.pi or {}).get("ip"):
                    sh["test"] = ("Not connected to any network", RED)
                else:
                    sh["test"] = ("Connected, but no internet (" + (r["why"] or "no answer") +
                                  ") - check the router or the Wi-Fi password", RED)
                e.dirty = True
            asyncio.ensure_future(go())
        elif kind == "wifi_page" and sh:
            sh["page"] = max(0, sh.get("page", 0) + a[1])
        elif kind == "wifi_pick" and sh:
            n = sh["nets"][a[1]]
            if n["secure"]:
                self.open_wifi_join(n["ssid"], True, False, n["ssid"] in sh.get("saved_ssids", ()))
            else:
                self.wifi_join(n["ssid"], False, "", False)
        elif kind == "wifi_other" and sh:
            self.open_wifi_join("", True, True)
        elif kind == "wifi_forget" and sh:
            ssid = a[1]
            sh["msg"] = "Forgetting..."

            async def go():
                r = await self.e.wifi_cmd("forget", {"name": "meshterm-" + ssid})
                self.e.set_status("Forgot " + ssid if r.get("ok") else "Couldn't forget it: " + r.get("error", ""))
                self.sheet = None
            asyncio.ensure_future(go())
        elif kind == "scrsleep":
            self.sheet = {"kind": "scrsleep"}
        elif kind == "scrsleep_set" and sh:
            self.sheet = None
            e.set_status(self.sleep_set(a[1]))
            self.e.dirty = True
        elif kind == "scrres":
            self.sheet = {"kind": "screenres"}
        elif kind == "scrres_set" and sh:
            self.sheet = None
            asyncio.ensure_future(e.set_screen(a[1]))
        elif kind == "sound":
            on = not e.sound_on()
            e.set_status(e.set_sound(on))
            if on:
                self.sound.preview(e.default_sound("dm"))
        elif kind == "maps":
            self.sheet = {"kind": "maps", "region": 0 if self.view_bbox() else 1, "detail": 0,
                          "view": self.view_bbox(), "msg": ""}
        elif kind == "mapsel" and sh:
            n = len(mapdata.REGIONS) + 1 if a[1] == "region" else len(mapdata.DETAILS)
            sh[a[1]] = (sh[a[1]] + a[2]) % n
            if a[1] == "region" and sh["region"] == 0 and not sh.get("view"):
                sh["region"] = (sh["region"] + a[2]) % n
        elif kind == "map_dl" and sh:
            name, bbox = self.map_choice(sh)
            mz = mapdata.DETAILS[sh["detail"]][0]
            sh["msg"] = self.downloads.add(name, bbox, mz)
        elif kind == "map_pause":
            self.downloads.pause(a[1])
        elif kind == "map_resume":
            self.downloads.resume(a[1])
        elif kind == "map_del":
            self.downloads.delete(a[1])
            self.tiles.vscan = 0
            self.tiles.vmem.clear()
            if self.sheet is None and self.screen == "map":
                self.act(("maps",))
        elif kind == "autoadd_toggle":
            s = e.settings_now()
            s["manual_add"] = not s["manual_add"]
            asyncio.create_task(e.apply_settings(s))
        else:
            return False
        e.dirty = True
        return True

    # -------------------------------------------------- modal
    def draw_modal(self):
        S = self.S
        dim = pygame.Surface((self.W, self.H), pygame.SRCALPHA)
        dim.fill((0, 0, 10, 160))
        self.scr.blit(dim, (0, 0))
        self.hits = []
        if self.e.modal == "help" or (self.modal and self.modal[0] == "help"):
            r = pygame.Rect(0, 0, min(self.W - S(40), S(1040)), self.H - S(60))
            r.center = (self.W // 2, self.H // 2)
            self.panel(r, CYAN, hi=True)
            self.text("Commands", (r.x + S(30), r.y + S(24)), "title", TEXT)
            lines = [("/join #name", "join a hashtag channel"), ("/join name KEY", "join a private channel (32 hex)"),
                     ("/leave [#name]", "leave the open (or named) channel"), ("/channels", "list channel slots"),
                     ("/name New Name", "rename this node"), ("/location lat,lon", "set this node's location"), ("/update", "check for a MeshHop update"), ("/remote on|off", "remote access (System > Remote access)"), ("/report [what]", "send a problem report with logs"), ("/request idea", "send a feature request"), ("/nick Name", "nickname for the open contact"), ("/radio retire|restore", "swap radios, keep your identity"), ("/add meshcore://…", "add a contact from a card"),
                     ("//text", "send a message that starts with /"), ("/ui lite", "switch to MeshHop Lite, the light interface"), ("Ctrl+A", "send a flood advert"),
                     ("F1 – F6", "switch screens"), ("Esc", "close this / clear input")]
            y = r.y + S(90)
            step = min(S(48), (r.bottom - S(30) - y) // len(lines))   # always fits inside the box
            for k, v in lines:
                self.text(k, (r.x + S(40), y), "bodyb", CYAN, maxw=S(330))
                self.text(v, (r.x + S(390), y), "body", DIM, maxw=r.right - S(30) - (r.x + S(390)))
                y += step
            self.hits.append((self.scr.get_rect(), ("close",)))
            return
        if self.modal[0] == "fw":
            fw = getattr(self.e, "fw", None) or {}
            r = pygame.Rect(0, 0, min(self.W - S(160), S(1200)), S(640))
            r.center = (self.W // 2, self.H // 2)
            self.panel(r, AMBER, hi=True)
            self.text("New radio firmware", (r.x + S(44), r.y + S(36)), "title", TEXT)
            self.text(f"Your {fw.get('model') or 'radio'} runs {fw.get('cur', '?')}. MeshCore has released {fw.get('latest', '?')}.",
                      (r.x + S(44), r.y + S(104)), "body", TEXT, maxw=r.w - S(88))
            self.text("Flash it with the MeshCore flasher. Open this address in Chrome or Edge on a computer",
                      (r.x + S(44), r.y + S(170)), "small", DIM, maxw=r.w - S(88))
            self.text("or phone, plug the radio into that device, pick your board and choose Companion (USB).",
                      (r.x + S(44), r.y + S(204)), "small", DIM, maxw=r.w - S(88))
            self.text(fw.get("flasher", self.e.FW_FLASHER), (r.x + S(44), r.y + S(262)), "title", AMBER, maxw=r.w - S(400))
            q = self.qr_surface(fw.get("flasher", self.e.FW_FLASHER), S(230))
            if q:
                self.scr.blit(q, (r.right - S(44) - q.get_width(), r.y + S(250)))
            can = bool(self.e.fw_flash_asset())
            self.text("Your messages, contacts and channels are kept by a normal update.", (r.x + S(44), r.y + S(340)),
                      "small", DIM, maxw=r.w - S(400))
            if can:
                self.text("This radio can also be flashed right here. It takes about a minute.", (r.x + S(44), r.y + S(380)),
                          "small", GREEN, maxw=r.w - S(400))
            self.button((r.x + S(44), r.bottom - S(110), S(280), S(70)), "Remind me later", ("fw_later",), DIM)
            if can:
                self.button((r.centerx - S(150), r.bottom - S(110), S(300), S(70)), "Flash from here", ("fw_flash_ask",), GREEN)
            self.button((r.right - S(44) - S(280), r.bottom - S(110), S(280), S(70)), "Dismiss", ("fw_dismiss",), AMBER)
            return
        if self.modal[0] == "flashing":
            e = self.e
            r = pygame.Rect(0, 0, min(self.W - S(160), S(1100)), S(480))
            r.center = (self.W // 2, self.H // 2)
            busy = getattr(e, "flashing", False)
            self.panel(r, AMBER if busy else (GREEN if getattr(e, "flash_ok", False) else RED), hi=True)
            self.text("Updating radio firmware" if busy else ("Radio firmware updated" if e.flash_ok else "Flashing didn't finish"),
                      (r.centerx, r.y + S(40)), "title", TEXT, "midtop")
            for i, ln in enumerate(self.wrap(getattr(e, "flash_msg", ""), "body", r.w - S(100))[:4]):
                self.text(ln, (r.centerx, r.y + S(130) + i * S(40)), "body", TEXT, "midtop")
            if busy:
                self.text("Do not unplug the radio or power off the Pi.", (r.centerx, r.bottom - S(120)), "bodyb", AMBER, "midtop")
                n = int(time.time() * 2) % 4
                self.text("working" + "." * n, (r.centerx, r.bottom - S(70)), "small", DIM, "midtop")
            else:
                self.button((r.centerx - S(150), r.bottom - S(110), S(300), S(70)), "Close", ("fw_flash_close",), GREEN)
            e.dirty = True if busy else e.dirty
            return
        if self.modal[0] == "updated":
            _, ver, old, notes = self.modal
            maxw = min(self.W - S(160), S(1100))
            lines = self.wrap(notes, "body", maxw - S(80))[:4] if notes else []
            r = pygame.Rect(0, 0, maxw, S(400) + S(40) * len(lines))
            r.center = (self.W // 2, self.H // 2)
            self.panel(r, GREEN, hi=True)
            self.text("Update complete", (r.centerx, r.y + S(40)), "title", TEXT, "midtop")
            self.text(f"You are now up to date on MeshHop {ver}", (r.centerx, r.y + S(110)), "bodyb", GREEN, "midtop")
            self.text(f"Updated from version {old}", (r.centerx, r.y + S(158)), "small", DIM, "midtop")
            y = r.y + S(215)
            for ln in lines:
                self.text(ln, (r.centerx, y), "body", TEXT, "midtop")
                y += S(40)
            self.button((r.centerx - S(300), r.bottom - S(100), S(280), S(70)), "Release notes", ("upd_notes",), PURPLE)
            self.button((r.centerx + S(20), r.bottom - S(100), S(280), S(70)), "Dismiss", ("close",), GREEN)
            return
        if self.modal[0] == "update":
            _, ver, notes = self.modal
            maxw = min(self.W - S(160), S(1200))
            lines = self.wrap(str(notes), "body", maxw - S(60))[:6] if notes else []
            r = pygame.Rect(0, 0, maxw, S(450) + S(40) * len(lines))
            r.center = (self.W // 2, self.H // 2)
            self.panel(r, MAGENTA, hi=True)
            self.text(f"MeshHop {ver} is ready", (r.centerx, r.y + S(40)), "title", TEXT, "midtop")
            self.text(f"You have {core.installed_version()}", (r.centerx, r.y + S(96)), "small", DIM, "midtop")
            y = r.y + S(150)
            for ln in lines:
                self.text(ln, (r.centerx, y), "body", TEXT, "midtop")
                y += S(40)
            auto = self.auto_update_on()
            left = max(0, int(getattr(self, "upd_deadline", time.time()) - time.time() + 0.99))
            self.text(f"Updating automatically in {left // 60}:{left % 60:02d}" if auto else "Choose when to update",
                      (r.centerx, r.bottom - S(285)), "title", AMBER if auto else DIM, "midtop")
            cb = pygame.Rect(0, 0, S(34), S(34))
            lab = "Update automatically when the countdown ends"
            lw = self.f["body"].width(lab)
            cb.topleft = (r.centerx - (S(34) + S(14) + lw) // 2, r.bottom - S(222))
            pygame.draw.rect(self.scr, INK, cb, border_radius=S(6))
            pygame.draw.rect(self.scr, MAGENTA, cb, max(1, S(3)), border_radius=S(6))
            if auto:
                pygame.draw.lines(self.scr, MAGENTA, False, [(cb.x + S(7), cb.centery), (cb.x + S(14), cb.bottom - S(9)),
                                                            (cb.right - S(6), cb.y + S(8))], max(2, S(4)))
            self.text(lab, (cb.right + S(14), cb.y + S(2)), "body", TEXT)
            self.hits.append((pygame.Rect(cb.x - S(8), cb.y - S(8), S(34) + S(14) + lw + S(24), S(50)), ("upd_auto",)))
            self.text("Updating takes about 10 seconds and restarts MeshHop.", (r.centerx, r.bottom - S(165)),
                      "small", DIM, "midtop")
            self.button((r.centerx - S(300), r.bottom - S(100), S(280), S(70)), "Update now", ("upd_now",), MAGENTA)
            self.button((r.centerx + S(20), r.bottom - S(100), S(280), S(70)), "Delay 30 min", ("upd_delay",), DIM)
            return
        kind, msg, action = self.modal
        # size the box to the question; wrap onto more lines when it's long
        maxw = min(self.W - S(120), S(1300)) - S(100)
        lines = self.wrap(msg, "title", maxw)
        tw = max(self.f["title"].width(ln) for ln in lines) if lines else 0
        lh = S(46)
        r = pygame.Rect(0, 0, max(S(720), tw + S(100)), S(200) + lh * len(lines))
        r.center = (self.W // 2, self.H // 2)
        self.panel(r, AMBER, hi=True)
        y = r.y + S(50)
        for ln in lines:
            self.text(ln, (r.centerx, y), "title", TEXT, "midtop")
            y += lh
        self.button((r.centerx - S(260), r.bottom - S(110), S(240), S(70)), "Yes", ("do", action), AMBER)
        self.button((r.centerx + S(20), r.bottom - S(110), S(240), S(70)), "Cancel", ("close",), DIM)

    # -------------------------------------------------- actions
    def act(self, a):
        kind = a[0]
        e = self.e
        dlog("ui: action %s%s" % (kind, (" " + str(a[1])[:40]) if len(a) > 1 and isinstance(a[1], (str, int)) else ""))
        if kind not in ("nodes_focus", "nodes_q", "nodes_filter", "sort", "fav"):
            self.node_focus = False                                  # clicking elsewhere leaves the search box
        if kind in ("sheet_close", "settings", "focus", "cycle", "form_save", "node", "node_pending", "node_msg",
                    "node_add", "node_reset", "node_share", "node_qr", "node_remove", "add_sheet", "card", "import",
                    "autoadd_toggle", "maps", "mapsel", "map_dl", "map_pause", "map_resume", "map_del", "web", "away", "report", "request", "nick_sheet", "nick_chat", "chat_qr", "mute", "nocount", "autorc", "rc_sheet", "rcopt", "sound", "notes", "scrres", "scrres_set", "scrsleep", "scrsleep_set", "tool", "tfocus", "tremember", "tools", "packets",
                    "rtab", "rrefresh", "rlogin", "rtool", "rcmd", "rcmd!", "rgrp", "rset", "radj", "rfocus", "rsend",
                    "snd_sheet", "snd_tab", "snd_pick", "perf", "top", "perf_toggle", "perf_fps", "perf_clear", "wifi", "wifi_test", "wifi_scan", "wifi_page", "wifi_pick", "wifi_other", "wifi_forget",
                    "swap", "swap_toggle", "swap_backup", "swap_restore", "swap_keep", "doom_ok", "console", "conrun", "feedfull", "nodebk", "blsheet", "blsave", "blgo"):
            self.sheet_act(a)
            return
        if kind == "screen":
            if a[1] == "system" and self.screen != "system":
                try:
                    self.shot_before = self.scr.copy()     # what the problem looked like, for "Report a problem"
                except Exception:
                    self.shot_before = None
            self.screen = a[1]
        elif kind == "opsort":
            if self.op_sort == a[1]:
                self.op_desc = not self.op_desc
            else:
                self.op_sort, self.op_desc = a[1], a[1] in ("ts", "snr")        # names and types start A-Z, hops nearest first
        elif kind in ("opfocus", "opfocus_relay"):
            relay = kind == "opfocus_relay"
            same = self.op_focus and self.op_focus.get("key") == a[1] and (self.op_focus.get("mode") == "relay") == relay
            self.op_focus = None if same else {"key": a[1], "name": a[2], "mode": "relay" if relay else "node", "via": False}
            dlog("outpost: following %s" % (self.op_focus or "everything"))
        elif kind == "pingreply":
            core.save_override({"ping_reply": "off" if e.ping_reply_on() else "on"})
            e.set_status("Reply to ping " + ("on" if e.ping_reply_on() else "off"))
        elif kind == "trkrec":
            core.save_override({"track_record": "off" if str(CFG.get("track_record", "off")).strip().lower() == "on" else "on"})
            e.set_status("Record node trails " + str(CFG.get("track_record", "off")))
        elif kind == "trkshow":
            order = ["off", "selected", "all"]
            core.save_override({"track_show": order[(order.index(self.track_mode()) + 1) % 3]})
            self.dirty = True
        elif kind == "follow":
            sk = getattr(self, "map_sel", None)
            self.map_follow = None if getattr(self, "map_follow", None) == sk else sk
            e.set_status("Following" if self.map_follow else "Stopped following")
            self.dirty = True
        elif kind == "remoteapi":
            on = str(CFG.get("remote_api", "off")).lower() in ("on", "yes", "true", "1")
            core.save_override({"remote_api": "off" if on else "on"})
            aw = getattr(e, "away", None) or {}
            if aw.get("state") == "Running":
                asyncio.create_task(e.away_cmd("refunnel"))
            e.set_status("Phone app " + ("off" if on else "on: tap Pair phone (QR) and scan it in the MeshHop app"))
            self.dirty = True
        elif kind == "remotepair":
            rm = getattr(e, "remote", None)
            if rm:
                aw = getattr(e, "away", None) or {}
                ip = (getattr(e, "pi", None) or {}).get("ip") or ""
                port = CFG.get("remote_port", 8765)
                host = (aw.get("dns") or "") if aw.get("state") == "Running" and aw.get("public") else ""
                ro = len(a) > 1 and a[1] == "read"
                code = rm.new_pair_code("read" if ro else "full")
                url = "meshhop://pair?code=%s&lan=%s:%s" % (code, ip, port) + ("&host=" + host if host else "")
                self.sheet = {"kind": "pairqr", "url": url, "t": time.time(), "code": code, "ro": ro}
        elif kind == "remoteforget":
            rm = getattr(e, "remote", None)
            if rm:
                rm.forget_all()
                e.set_status("All paired phones forgotten")
            self.dirty = True
        elif kind == "trkclear":
            e.set_status(e.track_clear())
            self.dirty = True
        elif kind == "msgpop":
            core.save_override({"msg_popup": "off" if self.msg_popup_on() else "on"})
            e.set_status("Message pop-up " + ("on" if self.msg_popup_on() else "off"))
        elif kind == "setsec":
            cs = self.set_coll()
            cs.symmetric_difference_update({a[1]})
            self.set_coll_save()
        elif kind == "setall":
            cs = self.set_coll()
            cs.clear()
            if a[1] == "collapse":
                cs.update(r[1] for r in self.settings_rows() if r[0] == "sec")
            self.set_coll_save()
        elif kind == "opclear":
            self.op_focus = None
        elif kind == "opvia" and self.op_focus:
            self.op_focus["via"] = not self.op_focus.get("via")
        elif kind in ("open", "select"):
            for i, cv in enumerate(e.order):
                if cv.key == a[1]:
                    e.sel = i
                    cv.unread = 0
            e.scroll = 0
            self.chat_scroll = 0
            self.screen = "chat"
        elif kind == "reply":
            self.buf = core.reply_prefix(a[1], a[2])
            self.cur = len(self.buf)
            e.set_status(f"Replying to {a[1]} - type your answer and press Send")
        elif kind == "send":
            self.send()
        elif kind == "quick":
            cv = e.current
            if cv:
                asyncio.ensure_future(e.send(cv, a[1]))
        elif kind == "resend":
            cv = e.current
            m = getattr(e, "_by_id", {}).get(a[1])
            if cv and m is not None and m.get("st") != "..":
                asyncio.ensure_future(e.resend(cv, m))
        elif kind == "theme":
            self.next_theme()
        elif kind == "layout":
            self.next_layout()
        elif kind == "outpost":
            e.set_status(e.set_outpost(not e.outpost()))
            if not self.sheet:
                self.sheet = {"kind": "hide" if e.outpost() else "hide_off"}
            self.e.dirty = True
        elif kind == "skin":
            self.next_skin()
        elif kind == "aa":
            e.autoadd_toggle(a[1])
        elif kind == "aahops":
            e.autoadd_hops_next()
        elif kind == "backup":
            e.set_status(e.backup_settings())
        elif kind == "rparam":
            asyncio.ensure_future(e.rparam_next(a[1]))
        elif kind == "verbose":
            on = str(CFG.get("log_verbose", "on")).lower() != "off"
            core.log("settings: extra logging -> %s" % ("off" if on else "on"))
            core.save_override({"log_verbose": "off" if on else "on"})
            e.set_status("Extra logging " + ("off" if on else "on"))
            self.e.dirty = True
        elif kind == "autoadv":
            order = ["off", "6h", "12h", "24h"]
            nxt = order[(order.index(e.auto_advert_label()) + 1) % 4]
            e.set_status(e.set_auto_advert(nxt))
            self.e.dirty = True
        elif kind == "coverage":
            asyncio.ensure_future(e.coverage_ping())
        elif kind == "blaster":
            e.set_status(e.set_blaster(not e.blaster()))
            self.e.dirty = True
        elif kind == "offline":
            on = not core.offline_mode()
            e.set_status(e.set_offline(on))
            self.sheet = {"kind": "doom" if on else "back"}
        elif kind == "fav":
            ct = a[1]
            e.set_status(e.toggle_fav(ct.get("public_key"), e.cname(ct)))
        elif kind == "nodes_filter":
            self.node_filter = a[1]
            self.nodes_scroll = 0
        elif kind == "nodes_q":
            self.node_q = a[1]
            self.nodes_scroll = 0
        elif kind == "nodes_focus":
            self.node_focus = True
            e.set_status("Type to search the node list - Esc clears")
        elif kind == "sort":
            k, rev = self.nodes_sort
            self.nodes_sort = (a[1], not rev if k == a[1] else a[1] in ("heard",))
        elif kind == "zoom":
            self.map_zoom(a[1])
        elif kind == "center":
            self.map_z = None
            self.map_init()
        elif kind == "savemap":
            c = getattr(self, "map_rect", self.content_rect())
            z = self.map_z
            x0 = self.map_c[0] - c.w / 2 / 256
            y0 = self.map_c[1] - c.h / 2 / 256
            lat1, lon1 = xy_latlon(x0, y0, z)
            lat2, lon2 = xy_latlon(x0 + c.w / 256, y0 + c.h / 256, z)
            n = self.tiles.save_area(lat1, lon1, lat2, lon2, z)
            e.set_status(f"Saving {n} map tiles for offline use" if n else "This area is already saved")
        elif kind == "advert":
            asyncio.create_task(e.advert())
        elif kind == "advert0":
            asyncio.create_task(e.advert(flood=False))
        elif kind == "reload":
            asyncio.create_task(e.reload())
        elif kind == "confirm":
            self.modal = ("confirm", a[1], a[2])
        elif kind == "upd_now":
            self.modal = None
            asyncio.create_task(e.install_update("install"))
        elif kind == "fw":
            fw = getattr(e, "fw", None) or {}
            if fw.get("new"):
                self.modal = ("fw",)
            else:
                asyncio.ensure_future(e.fw_check(manual=True))
        elif kind == "fwon":
            on = e.fw_on()
            core.save_override({"fw_check": "off" if on else "on"})
            core.log("settings: radio firmware check -> %s" % ("off" if on else "on"))
            e.set_status("Radio firmware check " + ("off" if on else "on"))
        elif kind == "fw_check_now":
            asyncio.create_task(e.fw_check(manual=True))
        elif kind == "fl_sel":
            fl, ports, port, boards, board = self.fl_state()
            n = {"p": len(ports), "s": 2, "b": len(boards)}[a[1]]
            if n:
                fl[a[1]] = (fl[a[1]] + a[2]) % n
            if a[1] in ("p", "s"):
                fl["auto"] = True
                if a[1] == "s" and fl["s"]:
                    asyncio.create_task(e.fw_custom_check())
            else:
                fl["auto"] = False
        elif kind == "fl_open":
            fl = self.fl_state()[0]
            fl["open"] = None if fl.get("open") == a[1] else a[1]
            fl["scroll"] = max(0, fl.get(a[1], 0) - 3) if fl["open"] else 0       # open with the current choice in view
        elif kind == "fl_close":
            self.fl_state()[0]["open"] = None
        elif kind == "fl_pick":
            fl, ports, port, boards, board = self.fl_state()
            k, j = a[1], a[2]
            n = {"p": len(ports), "s": 2, "b": len(boards), "x": len(self.fl_exp_list()) + 1}[k]
            if 0 <= j < n:
                fl[k] = j
                if k == "x":
                    pass
                elif k in ("p", "s"):
                    fl["auto"] = True
                    if k == "s" and fl["s"]:
                        asyncio.create_task(e.fw_custom_check())
                else:
                    fl["auto"] = False
            fl["open"] = None
            dlog("flasher: chose %s #%s" % (k, j))
        elif kind == "fl_check":
            asyncio.create_task(e.fw_check(manual=True))
            asyncio.create_task(e.fw_custom_check(manual=True))
            e.set_status("Checking for firmware...")
        elif kind == "fl_go":
            fl, ports, port, boards, board = self.fl_state()
            xb = self.fl_exp_pick()
            if port and (board or xb):
                what = (xb["label"] + " (EXPERIMENTAL, untested)") if xb else board["label"]
                self.modal = ("confirm", f"Flash {what} onto {port['label'][:40]}? Do not unplug it.", ("fl_go_ok",))
        elif kind == "fl_go_ok":
            fl, ports, port, boards, board = self.fl_state()
            xb = self.fl_exp_pick()
            if xb:
                board = xb
            if port and board:
                job = self.fl_job(board, bool(xb), fl)
                if port["mine"]:
                    e.fw_ack()
                asyncio.create_task(e.fw_flash(port["port"], job))
        elif kind == "fl_save":
            fl, ports, port, boards, board = self.fl_state()
            xb = self.fl_exp_pick()
            if xb or board:
                asyncio.create_task(e.fw_save(self.fl_job(xb or board, bool(xb), fl)))
        elif kind == "noop":
            pass
        elif kind == "fw_flash_ask":
            self.modal = ("confirm", f"Flash {(getattr(e, 'fw', None) or {}).get('latest', 'the new firmware')} onto this radio now?",
                          ("fw_flash_go",))
        elif kind == "fw_flash_go":
            e.fw_ack()
            asyncio.create_task(e.fw_flash())
        elif kind == "fw_flash_close":
            e.flash_done = False
            self.modal = None
        elif kind in ("fw_later", "fw_dismiss"):
            if kind == "fw_dismiss":
                e.fw_ack()
            self.modal = None
        elif kind == "upd_notes":
            self.modal = None
            e.modal = None
            self.open_notes()
        elif kind == "upd_auto":
            on = self.auto_update_on()
            core.save_override({"auto_update": "off" if on else "on"})
            core.log("settings: auto-update -> %s" % ("off" if on else "on"))
            self.upd_deadline = time.time() + self.UPD_COUNTDOWN
        elif kind == "autoupd":
            on = self.auto_update_on()
            core.save_override({"auto_update": "off" if on else "on"})
            core.log("settings: auto-update -> %s" % ("off" if on else "on"))
            e.set_status("Auto-update " + ("off" if on else "on"))
        elif kind in ("upd_later", "upd_delay") or (kind == "close" and self.modal and self.modal[0] == "update"):
            self._upd_delay_until = time.time() + self.UPD_DELAY
            self._upd_offered = None
            core.dlog("update: delayed 30 min")
            self.modal = None
            e.modal = None
        elif kind == "close":
            if self.modal and self.modal[0] == "flashing":
                if not getattr(e, "flashing", False):
                    e.flash_done = False
                    self.modal = None
                return
            self.modal = None
            e.modal = None
        elif kind == "do":
            self.modal = None
            self.act(a[1])
        elif kind == "screen_settings":
            self.open_settings()
        elif kind == "ui":
            try:
                with open(os.path.join(DATA_DIR, "ui"), "w") as f:
                    f.write(a[1] + "\n")
            except OSError as ex:
                e.set_status(f"Couldn't switch: {ex}")
                return
            self.running = False
        elif kind == "power":
            if a[1] == "quit":
                asyncio.create_task(e.command("/quit"))
            else:
                e.power(a[1])
        elif kind == "pickloc":
            self.pick_loc = not self.pick_loc
            if self.pick_loc:
                self.screen = "map"
                if not e.connected:
                    self.pick_loc = False
                    e.set_status("Connect the radio first - the location is stored on it")
        elif kind == "setloc":
            self.pick_loc = False
            asyncio.create_task(e.set_location(a[1], a[2]))
        elif kind == "update":
            if a[1] == "check":
                asyncio.create_task(e.check_update())
            else:
                asyncio.create_task(e.install_update(a[1]))
        e.dirty = True

    def send(self):
        e = self.e
        text = self.buf.strip()
        if not text:
            return
        self.buf, self.cur = "", 0
        if text.startswith("/") and not text.startswith("//"):
            asyncio.create_task(e.command(text))
            return
        if text.startswith("//"):
            text = text[1:]
        if e.current:
            self.chat_scroll = 0
            asyncio.create_task(e.send(e.current, text))

    def screenshot(self, name=None):
        os.makedirs(os.path.join(DATA_DIR, "screenshots"), exist_ok=True)
        p = os.path.join(DATA_DIR, "screenshots", name or time.strftime("meshdash-%Y%m%d-%H%M%S.png"))
        pygame.image.save(self.scr, p)
        return p

    # -------------------------------------------------- input
    def key_repeat_guard(self, key):
        now = time.monotonic()
        rep = key == self._last_key and now - self._last_key_t < 0.6
        self._last_key, self._last_key_t = key, now
        return rep

    # -------------------------------------------------- remote screen (web access shows this exact screen)
    def hover_key(self, pos):
        """Which clickable thing is under the pointer (None for nothing)."""
        for r, a in reversed(self.hits):
            if r.collidepoint(pos):
                return (r.x, r.y, r.w, r.h)
        return None

    def pump(self):
        """Let SDL move the mouse pointer while a slow frame is still being drawn."""
        now = time.perf_counter()
        if now - getattr(self, "_pump_t", 0) > 0.02:
            self._pump_t = now
            try:
                pygame.event.pump()
            except pygame.error:
                pass

    def mouse_pos(self):
        """Where the pointer is: the browser's pointer if it moved last, else the Pi's mouse."""
        rp = getattr(self, "remote_mouse", None)
        if rp and time.time() - rp[1] < 5:
            return rp[0]
        ep = getattr(self, "ev_pos", None)
        if ep:
            return ep[0]            # last pointer event (also covers VNC, which pygame.mouse can't see)
        return pygame.mouse.get_pos()

    def feed_info(self):
        return {"w": self.W, "h": self.H}

    def push_input(self, events):
        """Called by the web server (same thread, asyncio): queue browser input for the main loop."""
        if not hasattr(self, "remote_q"):
            self.remote_q = collections.deque(maxlen=400)
        self.remote_q.extend(events[:100])

    REMOTE_KEYS = {"Enter": "K_RETURN", "Backspace": "K_BACKSPACE", "Escape": "K_ESCAPE", "Tab": "K_TAB",
                   "Delete": "K_DELETE", "ArrowUp": "K_UP", "ArrowDown": "K_DOWN", "ArrowLeft": "K_LEFT",
                   "ArrowRight": "K_RIGHT", "PageUp": "K_PAGEUP", "PageDown": "K_PAGEDOWN", "Home": "K_HOME",
                   "End": "K_END", "-": "K_MINUS", "=": "K_EQUALS", "+": "K_PLUS",
                   **{f"F{i}": f"K_F{i}" for i in range(1, 13)}}

    def remote_events(self):
        q = getattr(self, "remote_q", None)
        while q:
            r = q.popleft()
            t = r.get("t")
            try:
                if t in ("down", "up", "move"):
                    pos = (max(0, min(self.W - 1, int(r["x"]))), max(0, min(self.H - 1, int(r["y"]))))
                    self.remote_mouse = (pos, time.time())
                    if t == "move":
                        ev = pygame.event.Event(pygame.MOUSEMOTION, pos=pos, rel=(0, 0), buttons=(0, 0, 0))
                    else:
                        ev = pygame.event.Event(pygame.MOUSEBUTTONDOWN if t == "down" else pygame.MOUSEBUTTONUP,
                                                pos=pos, button=1)
                elif t == "wheel":
                    ev = pygame.event.Event(pygame.MOUSEWHEEL, x=0, y=1 if float(r.get("dy", 0)) < 0 else -1)
                elif t == "tscroll":
                    # a finger dragging on a touch screen: pan the map, or scroll whatever is under the finger
                    pos = (max(0, min(self.W - 1, int(r["x"]))), max(0, min(self.H - 1, int(r["y"]))))
                    dx, dy = float(r.get("dx", 0)), float(r.get("dy", 0))
                    self.remote_mouse = (pos, time.time())
                    if self.screen == "map" and not (self.sheet or self.modal) and self.map_c:
                        cx, cy = self.map_c
                        self.map_c = (cx - dx / 256, cy - dy / 256)
                        self.e.dirty = True
                        continue
                    self._tacc = getattr(self, "_tacc", 0.0) + dy
                    step = self.S(40)
                    while abs(self._tacc) >= step:
                        n = 1 if self._tacc > 0 else -1
                        self._tacc -= n * step
                        self.handle(pygame.event.Event(pygame.MOUSEWHEEL, x=0, y=n))
                    self.e.dirty = True
                    continue
                elif t == "text":
                    txt = str(r.get("text", ""))[:200]
                    if not txt:
                        continue
                    ev = pygame.event.Event(pygame.TEXTINPUT, text=txt, remote=True)
                elif t == "key":
                    name = self.REMOTE_KEYS.get(str(r.get("key")))
                    key = getattr(pygame, name) if name else None
                    if key is None and len(str(r.get("key"))) == 1:
                        key = pygame.key.key_code(str(r["key"]).lower())
                    if key is None:
                        continue
                    mod = (pygame.KMOD_LSHIFT if r.get("shift") else 0) | (pygame.KMOD_LCTRL if r.get("ctrl") else 0) \
                        | (pygame.KMOD_LALT if r.get("alt") else 0)
                    ev = pygame.event.Event(pygame.KEYDOWN, key=key, mod=mod, unicode="", scancode=0, remote=True)
                else:
                    continue
            except (KeyError, ValueError, TypeError):
                continue
            self.handle(ev)
            self.e.dirty = True

    def stream_tick(self):
        """While a browser is watching, grab the screen a few times a second (only when it changed)
        and JPEG-encode it in a worker thread."""
        watching = getattr(self, "viewers", 0) > 0 or time.time() - getattr(self, "view_t", 0) < 3
        if not watching or getattr(self, "encoding", False):
            return
        now = time.time()
        fps = 8 if self.drag or self.screen == "map" else 5
        if now - getattr(self, "last_cap", 0) < 1 / fps or getattr(self, "cap_drawn", -1) == self.draw_count:
            return
        self.last_cap, self.cap_drawn, self.encoding = now, self.draw_count, True
        surf = self.scr.copy()

        def enc():
            try:
                # pygame leaks memory saving a JPEG into a BytesIO (~0.2 MB a frame, gigabytes over an hour
                # of remote viewing). Saving to a file in RAM (/dev/shm) doesn't leak.
                path = os.path.join("/dev/shm" if os.path.isdir("/dev/shm") else core.DATA_DIR,
                                    f"meshhop-frame-{os.getpid()}.jpg")
                pygame.image.save(surf, path)
                with open(path, "rb") as f:
                    self.frame = f.read()
                self.frame_seq = getattr(self, "frame_seq", 0) + 1
            except Exception as ex:
                log(f"screen capture failed: {ex!r}")
            finally:
                self.encoding = False
        threading.Thread(target=enc, daemon=True).start()

    REPEAT_KEYS = (pygame.K_BACKSPACE, pygame.K_DELETE, pygame.K_LEFT, pygame.K_RIGHT, pygame.K_UP, pygame.K_DOWN,
                   pygame.K_PAGEUP, pygame.K_PAGEDOWN)
    MOD_KEYS = (pygame.K_LSHIFT, pygame.K_RSHIFT, pygame.K_LCTRL, pygame.K_RCTRL, pygame.K_LALT, pygame.K_RALT,
                pygame.K_LGUI, pygame.K_RGUI, pygame.K_CAPSLOCK, pygame.K_NUMLOCK, pygame.K_MODE)

    def health_check(self):
        """Every 5 minutes one line with the things that explain most problems: frame timing, CPU, heat, load,
        radio traffic, Wi-Fi, web viewers, drive-write pressure. Cheap: a few small /proc reads."""
        now = time.monotonic()
        if now - self._health_t < 300:
            return
        e = self.e
        fr, self._fr = self._fr, [0, 0.0, 0.0]
        cpu0, wall0 = self._health_cpu
        cpu1 = time.process_time()
        self._health_cpu, self._health_t = (cpu1, now), now
        pi = e.pi or {}
        rx, tx = getattr(e, "rx_n", 0), getattr(e, "tx_n", 0)
        r0, t0 = self._health_rxtx
        self._health_rxtx = (rx, tx)
        st = e.stats or {}
        keep = {k: st[k] for k in ("battery_mv", "noise_floor", "last_rssi", "last_snr", "tx_air_secs", "rx_air_secs",
                                    "n_recv_errors", "queue_len", "errors", "uptime_secs") if k in st}
        try:
            la = "%.2f" % os.getloadavg()[0]
        except OSError:
            la = "?"
        tl = getattr(self.tiles, "stats", None) or {}
        dlog("health: frames=%d avg=%.0fms max=%.0fms | app cpu %.0f%% load %s temp %s | radio %s rx+%d tx+%d | "
             "wifi=%s usb_trips=%s viewers=%s | tiles ok/fail=%s/%s | stats=%s" % (
                 fr[0], fr[1] / max(1, fr[0]), fr[2], 100 * (cpu1 - cpu0) / max(1e-6, now - wall0), la, pi.get("temp"),
                 "up" if e.connected else "DOWN", rx - r0, tx - t0, pi.get("wifi_dbm"), pi.get("usb_trips"),
                 getattr(self, "viewers", 0), tl.get("ok", 0), tl.get("fail", 0), keep))

    def mem_check(self):
        """Every 10 min note memory use in the log (it goes into problem reports), and every 30 s free the
        picture caches if the Pi is running short (1 GB Pi 3s)."""
        now = time.monotonic()
        if now - getattr(self, "_mem_t", 0) < 30:
            return
        self._mem_t = now
        try:
            st = open("/proc/self/status").read()
            rss = int(st.split("VmRSS:")[1].split()[0]) // 1024
            mi = open("/proc/meminfo").read()
            total = int(mi.split("MemTotal:")[1].split()[0]) // 1024
            avail = int(mi.split("MemAvailable:")[1].split()[0]) // 1024
        except (OSError, IndexError, ValueError):
            return
        low = avail < max(60, total // 7)      # 60 MB floor: small Pis (Zero 2 W, 415 MB) sit near 100 MB free normally
        if low:
            self.tiles.mem.clear()
            self.tiles.vmem.clear()
            for k in [k for k in self.__dict__ if k.endswith("_cache") and isinstance(self.__dict__[k], dict)]:
                self.__dict__[k].clear()
            self._pc_bytes = 0
            import gc
            gc.collect()
        if low or now - getattr(self, "_mem_log_t", -1e9) > 600:
            self._mem_log_t = now
            import gc
            kinds = collections.Counter(type(o).__name__ for o in gc.get_objects())
            msgs = sum(len(c.msgs) for c in self.e.convs.values())
            log(f"memory: app {rss} MB, Pi {total - avail}/{total} MB used{' - LOW, caches cleared' if low else ''}"
                f"  screen={self.W}x{self.H} panels={len(self.panel_cache)}/{getattr(self, '_pc_bytes', 0) >> 20}MB"
                f" tiles={len(self.tiles.mem)}+{len(self.tiles.vmem)} chats={len(self.e.convs)} msgs={msgs}"
                f" nodes={len(getattr(self.e, 'nodedb', {}))} top={kinds.most_common(5)}")

    def key_tick(self):
        """Hold-to-repeat for Backspace / Delete / arrows only, and never straight after a slow frame."""
        now = time.monotonic()
        stalled = now - self._loop_t > 0.15
        self._loop_t = now
        if self._down:                                  # forget keys the keyboard says are up (a lost key-up)
            try:
                pr = pygame.key.get_pressed()
                self._down = {k for k in self._down if pr[k]}
            except (IndexError, pygame.error):
                self._down.clear()
        h = self._held
        if not h:
            return
        key, mod, t_next = h
        try:
            down = pygame.key.get_pressed()[key]
        except (IndexError, pygame.error):
            down = False
        if not down:
            self._held = None
        elif stalled:
            self._held = (key, mod, now + 0.3)          # the key-up may still be queued: wait and see
        elif now >= t_next:
            self._held = (key, mod, now + 0.05)
            self.handle(pygame.event.Event(pygame.KEYDOWN, key=key, mod=mod, unicode="", scancode=0, synthetic=True))

    def handle(self, ev):
        e = self.e
        if ev.type in (pygame.MOUSEMOTION, pygame.MOUSEBUTTONDOWN, pygame.MOUSEBUTTONUP) and hasattr(ev, "pos"):
            self.ev_pos = (ev.pos, time.time())
        if ev.type in (pygame.KEYDOWN, pygame.MOUSEMOTION, pygame.MOUSEBUTTONDOWN, pygame.MOUSEBUTTONUP,
                       pygame.MOUSEWHEEL, pygame.TEXTINPUT) and not getattr(ev, "synthetic", False):
            self.last_input = time.time()
            if self.asleep:                    # the first touch only wakes the screen
                self.sleep_wake()
                return
        # Typed letters: exactly one per real key press. Letters that arrive without a key press are the keyboard's
        # auto-repeat - on a busy Pi the key-up comes late and a quick tap turns into "youuuuuuu", so drop them.
        if ev.type == pygame.KEYDOWN and not getattr(ev, "synthetic", False) and not getattr(ev, "remote", False):
            if ev.key not in self.MOD_KEYS:
                if ev.key in self._down:               # a repeat of a key that is already down is not a new press
                    dlog("keys: ignored a repeated %s" % pygame.key.name(ev.key))
                else:
                    self._down.add(ev.key)
                    self._text_budget = min(3, self._text_budget + 1)
            if ev.key in self.REPEAT_KEYS:
                self._held = (ev.key, ev.mod, time.monotonic() + 0.45)
            elif ev.key not in self.MOD_KEYS:
                self._held = None
        elif ev.type == pygame.KEYUP:
            self._down.discard(ev.key)
            if self._held and self._held[0] == ev.key:
                self._held = None
        elif ev.type == pygame.TEXTINPUT and not getattr(ev, "remote", False):
            if self._text_budget <= 0:
                return
            self._text_budget -= 1
        if ev.type == pygame.QUIT:
            self.running = False
        elif ev.type == pygame.MOUSEBUTTONDOWN and ev.button == 1:
            for r, a in reversed(self.hits):
                if r.collidepoint(ev.pos):
                    self.act(a)
                    return
            if self.screen == "map" and getattr(self, "map_rect", None) and self.map_rect.collidepoint(ev.pos):
                if self.pick_loc:
                    inner, x0, y0, z = self.map_view
                    lat, lon = xy_latlon(x0 + (ev.pos[0] - inner.x) / 256, y0 + (ev.pos[1] - inner.y) / 256, z)
                    self.modal = ("confirm", f"Set this node's location to {lat:.5f}, {lon:.5f}?",
                                  ("setloc", lat, lon))
                    return
                self.drag = (ev.pos, self.map_c)
                self._map_down = ev.pos
        elif ev.type == pygame.MOUSEBUTTONUP and ev.button == 1:
            dn = getattr(self, "_map_down", None)
            self._map_down = None
            self.drag = None
            if dn and self.screen == "map" and abs(ev.pos[0] - dn[0]) < 8 and abs(ev.pos[1] - dn[1]) < 8 and not self.pick_loc \
                    and getattr(self, "map_rect", None) and self.map_rect.collidepoint(ev.pos):
                dlog("map click %s hits=%d" % (ev.pos, len(getattr(self, "map_hits", []))))
                best = min(getattr(self, "map_hits", []), key=lambda h: (h[0] - ev.pos[0]) ** 2 + (h[1] - ev.pos[1]) ** 2, default=None)
                if best and (best[0] - ev.pos[0]) ** 2 + (best[1] - ev.pos[1]) ** 2 <= self.S(20) ** 2:
                    self.map_sel = best[2]
                else:
                    self.map_sel = None
                    self.map_follow = None
                e.dirty = True
                self.dirty = True
                dlog("map select %s" % (self.map_sel,))
        elif ev.type == pygame.MOUSEMOTION:
            if self.drag:
                (sx, sy), (cx, cy) = self.drag
                self.map_c = (cx - (ev.pos[0] - sx) / 256, cy - (ev.pos[1] - sy) / 256)
                e.dirty = True
            else:
                # Only redraw when the pointer moves onto or off something clickable (hover highlight).
                # Redrawing the whole screen on every tiny move made the pointer jerky on slower Pis.
                hv = self.hover_key(ev.pos)
                old = getattr(self, "_hover", None)
                if hv != old:
                    self._hover = hv
                    rw = self.S(92)
                    if ((old is None or old[0] < rw) and (hv is None or hv[0] < rw) and not e.dirty
                            and not (self.sheet or self.modal or e.modal)):
                        self.rail_frame()            # only the tab strip changed: redraw just that, right now
                    else:
                        e.dirty = True
        elif ev.type == pygame.MOUSEWHEEL and self.sheet and self.sheet.get("kind") == "console":
            self.sheet["scroll"] = max(0, self.sheet.get("scroll", 0) + ev.y * 3)
            e.dirty = True
        elif ev.type == pygame.MOUSEWHEEL and self.sheet and self.sheet.get("kind") in ("notes", "find", "feed"):
            self.sheet["scroll"] -= ev.y * self.S(90)
            e.dirty = True
        elif ev.type == pygame.MOUSEWHEEL:
            pos = self.mouse_pos()
            if self.screen == "map":
                self.map_zoom(1 if ev.y > 0 else -1, pos)
            elif self.screen == "chat":
                c = self.content_rect()
                if pos[0] < c.x + self.S(380):
                    self.list_scroll = max(0, min(getattr(self, "list_max", 0), self.list_scroll - ev.y * self.S(60)))
                else:
                    self.chat_scroll = max(0, min(getattr(self, "chat_max", 0), self.chat_scroll + ev.y * self.S(80)))
            elif self.screen == "nodes":
                self.nodes_scroll = max(0, min(getattr(self, "nodes_max", 0), self.nodes_scroll - ev.y * self.S(92)))
            elif self.screen == "flasher" and (getattr(self, "fl", None) or {}).get("open"):
                fl = self.fl
                fl["scroll"] = max(0, min(fl.get("max_scroll", 0), fl.get("scroll", 0) - ev.y))
            elif self.screen == "settings":
                self.set_scroll = max(0, min(getattr(self, "settings_max", 0), getattr(self, "set_scroll", 0) - ev.y * self.S(90)))
            e.dirty = True
        elif ev.type == pygame.TEXTINPUT and self.sheet and not self.modal:
            self.sheet_text(ev.text)
            e.dirty = True
        elif ev.type == pygame.TEXTINPUT and self.screen == "nodes" and not self.modal:
            if len(self.node_q) < 40:
                self.node_q += ev.text
                self.nodes_scroll = 0
            e.dirty = True
        elif ev.type == pygame.TEXTINPUT:
            if self.screen != "chat" and not self.modal:
                self.screen = "chat"
            if len(self.buf) + len(ev.text) <= core.MAX_LEN * core.MAX_PARTS and not self.modal:
                self.buf = self.buf[:self.cur] + ev.text + self.buf[self.cur:]
                self.cur += len(ev.text)
            e.dirty = True
        elif ev.type == pygame.KEYDOWN:
            self.keydown(ev)
            e.dirty = True

    def keydown(self, ev):
        e = self.e
        k, mod = ev.key, ev.mod
        fkeys = {pygame.K_F1: 0, pygame.K_F2: 1, pygame.K_F3: 2, pygame.K_F4: 3, pygame.K_F5: 4, pygame.K_F6: 5, pygame.K_F7: 6, pygame.K_F8: 7, pygame.K_F9: 8}
        action_key = k in fkeys or k in (pygame.K_RETURN, pygame.K_KP_ENTER, pygame.K_F12) or \
            (k == pygame.K_a and mod & pygame.KMOD_CTRL)
        if action_key:
            if self.key_repeat_guard(k):
                return
        else:
            self._last_key = None
        if k == pygame.K_F12:
            # screenshot works on every screen, including open sheets and dialogs
            e.set_status("Screenshot saved: " + self.screenshot())
            return
        if self.modal or e.modal:
            if k == pygame.K_ESCAPE:
                self.act(("close",))
            elif k in (pygame.K_RETURN, pygame.K_KP_ENTER) and self.modal and self.modal[0] == "confirm":
                self.act(("do", self.modal[2]))
            elif k in (pygame.K_RETURN, pygame.K_KP_ENTER) and self.modal and self.modal[0] == "updated":
                self.act(("close",))
            elif k in (pygame.K_RETURN, pygame.K_KP_ENTER) and self.modal and self.modal[0] == "update":
                self.act(("upd_now",))
            elif e.modal:
                self.act(("close",))
            return
        if self.sheet:
            self.sheet_key(ev)
            return
        if k in fkeys:
            if not (SCREENS[fkeys[k]] == "chat" and e.outpost()):
                self.screen = SCREENS[fkeys[k]]
        elif k == pygame.K_F12:
            e.set_status("Screenshot saved: " + self.screenshot())
        elif k == pygame.K_a and mod & pygame.KMOD_CTRL:
            self.act(("advert",))
        elif k in (pygame.K_RETURN, pygame.K_KP_ENTER):
            if self.screen == "chat" or self.buf:
                self.screen = "chat"
                self.send()
        elif self.screen == "nodes" and self.node_q and k in (pygame.K_BACKSPACE, pygame.K_ESCAPE):
            self.node_q = self.node_q[:-1] if k == pygame.K_BACKSPACE else ""
            self.nodes_scroll = 0
        elif k == pygame.K_BACKSPACE:
            if self.cur > 0:
                self.buf = self.buf[:self.cur - 1] + self.buf[self.cur:]
                self.cur -= 1
        elif k == pygame.K_DELETE:
            self.buf = self.buf[:self.cur] + self.buf[self.cur + 1:]
        elif k == pygame.K_LEFT:
            self.cur = max(0, self.cur - 1)
        elif k == pygame.K_RIGHT:
            self.cur = min(len(self.buf), self.cur + 1)
        elif k == pygame.K_HOME:
            self.cur = 0
        elif k == pygame.K_END:
            self.cur = len(self.buf)
        elif k == pygame.K_ESCAPE:
            self.buf, self.cur = "", 0
            self.pick_loc = False
            if getattr(self, "fl", None):
                self.fl["open"] = None
        elif k in (pygame.K_UP, pygame.K_DOWN):
            if self.screen == "map":
                self.map_c = (self.map_c[0], self.map_c[1] + (-0.5 if k == pygame.K_UP else 0.5))
            else:
                e.switch(-1 if k == pygame.K_UP else 1)
                self.chat_scroll = 0
                self.screen = "chat" if self.screen in ("chat", "home") else self.screen
        elif k == pygame.K_PAGEUP:
            self.chat_scroll += self.S(400)
        elif k == pygame.K_PAGEDOWN:
            self.chat_scroll = max(0, self.chat_scroll - self.S(400))
        elif self.screen == "settings" and k in (pygame.K_UP, pygame.K_DOWN, pygame.K_PAGEUP, pygame.K_PAGEDOWN,
                                                  pygame.K_HOME, pygame.K_END):
            st = {pygame.K_UP: -1, pygame.K_DOWN: 1, pygame.K_PAGEUP: -6, pygame.K_PAGEDOWN: 6}.get(k)
            cur = getattr(self, "set_scroll", 0)
            self.set_scroll = max(0, min(getattr(self, "settings_max", 0), cur + st * self.S(82) if st else (0 if k == pygame.K_HOME else 10 ** 6)))
        elif k in (pygame.K_PLUS, pygame.K_EQUALS, pygame.K_KP_PLUS) and self.screen == "map":
            self.map_zoom(1)
        elif k in (pygame.K_MINUS, pygame.K_KP_MINUS) and self.screen == "map":
            self.map_zoom(-1)

    # -------------------------------------------------- main loop
    def perf(self, kind, t0):
        """Frame timings, written to /tmp/meshhop-perf every 10 s while that file exists (for tuning)."""
        if not os.path.exists("/tmp/meshhop-perf"):
            return
        p = self.__dict__.setdefault("_perf", {"t": time.time()})
        p.setdefault(kind, []).append((time.perf_counter() - t0) * 1000)
        if time.time() - p["t"] >= 10:
            out = [f"{k}: n={len(v)} avg={sum(v) / len(v):.1f}ms max={max(v):.1f}ms"
                   for k, v in p.items() if k != "t" and v]
            try:
                with open("/tmp/meshhop-perf", "a") as f:
                    f.write(time.strftime("%H:%M:%S ") + "  ".join(out) + "\n")
            except OSError:
                pass
            self._perf = {"t": time.time()}

    async def run(self):
        e = self.e

        def on_task_error(loop, ctx):
            if time.monotonic() - getattr(self, "_aerr_t", 0) > 10:
                self._aerr_t = time.monotonic()
                exc = ctx.get("exception")
                log("async error: %s %s" % (ctx.get("message", ""), "".join(
                    __import__("traceback").format_exception(type(exc), exc, exc.__traceback__))[-900:] if exc else ""))
        asyncio.get_running_loop().set_exception_handler(on_task_error)
        asyncio.create_task(e.radio_loop())
        self.apply_perf()
        tour_t = time.time()
        tour_i = -1
        while self.running and not getattr(e, "quit_requested", False):
            for ev in pygame.event.get():
                if ev.type in (pygame.MOUSEMOTION, pygame.MOUSEBUTTONDOWN):
                    self.remote_mouse = None   # the Pi's own mouse is in use again
                self.handle(ev)
            self.remote_events()
            self.key_tick()
            if self.sleep_check():
                await asyncio.sleep(0.15)
                continue
            self.mem_check()
            self.health_check()
            e.refresh_pi()
            got_tiles = self.tiles.poll()
            if now_tick(self, 1.0):
                if self.downloads.tick():
                    e.dirty = True
            while not self.tiles.done.empty():
                self.tiles.done.get()
                got_tiles = True
            if self.screen == "chat" and e.current and e.current.unread:
                e.current.unread = 0
            now = time.time()
            self.perf_tick()
            if self.screen != getattr(self, "_logged_screen", None):
                dlog("ui: screen %s -> %s" % (getattr(self, "_logged_screen", None), self.screen))
                self._logged_screen = self.screen
            vw = getattr(self, "viewers", 0)
            if vw != getattr(self, "_logged_viewers", 0):
                dlog("web: viewers %d -> %d" % (getattr(self, "_logged_viewers", 0), vw))
                self._logged_viewers = vw
            interval = self.idle_interval(now)
            if (getattr(self, "viewers", 0) > 0 or now - getattr(self, "view_t", 0) < 3) \
                    and getattr(self, "remote_mouse", None):   # (browser mouse moves still redraw)
                interval = min(interval, 0.2)   # keep hover highlights current for the browser
            if getattr(e, "dirty_packets", False) and self.sheet and self.sheet.get("kind") == "packets" \
                    and now - self.last_draw > 1:
                e.dirty = True                         # the packet monitor updates live (at most once a second)
            e.dirty_packets = False if (self.sheet or {}).get("kind") == "packets" else getattr(e, "dirty_packets", False)
            if self.sheet and self.sheet.get("kind") == "top" and now - self.last_draw >= 1:
                e.dirty = True                         # the process list (the reader thread refreshes it every 2 s)
            self.upd_tick(now)
            if self.sheet and self.sheet.get("kind") == "perf" and now - self.last_draw >= 1:
                e.dirty = True                         # the Performance panel's live numbers
            if e.dirty or got_tiles or self.drag or getattr(self, "zoomanim", None) or now - self.last_draw >= interval:
                e.dirty = False
                self.clock_t = now
                t0 = time.perf_counter()
                self.draw()
                self.perf("full", t0)
                self.pf()["acc"]["draw"] = self.pf()["acc"].get("draw", 0) + (time.perf_counter() - t0) * 1000
                self.last_draw = now
                self.draw_count = getattr(self, "draw_count", 0) + 1
            elif int(now) != int(getattr(self, "clock_t", 0)) and self.clock_only_ok():
                self.clock_t = now
                t0 = time.perf_counter()
                self.clock_frame()
                self.perf("clock", t0)
            self.lights_tick(time.time())
            self.stream_tick()
            if self.tour:
                # MESHDASH_TOUR=<dir>: after the radio settles, save one screenshot of each screen, then quit
                if tour_i == -1 and (e.connected and now - tour_t > 12 or now - tour_t > 40):
                    tour_i, tour_t = 0, now
                steps = SCREENS + ["settings", "add", "card", "node", "maps", "web", "report", "request", "nick", "notes"]
                if tour_i >= 0 and now - tour_t > 2.5:
                    os.makedirs(self.tour, exist_ok=True)
                    step = steps[tour_i]
                    self.sheet = None
                    if step in SCREENS:
                        self.screen = step
                    else:
                        self.screen = "nodes"
                        if step == "settings":
                            self.open_settings()
                        elif step == "add":
                            self.act(("add_sheet",))
                        elif step == "card":
                            self.act(("card",))
                        elif step == "notes":
                            self.screen = "system"
                            self.open_notes()
                        elif step == "request":
                            self.screen = "system"
                            self.open_request()
                        elif step == "nick" and self.contact_list():
                            self.open_nick(sorted(self.contact_list(), key=lambda c: -(c.get("last_advert") or 0))[0])
                        elif step == "report":
                            self.screen = "system"
                            self.open_report()
                        elif step == "web":
                            self.screen = "system"
                            self.open_web()
                        elif step == "maps":
                            self.screen = "map"
                            self.draw()
                            self.act(("maps",))
                        elif step == "node" and self.contact_list():
                            self.act(("node", sorted(self.contact_list(), key=lambda c: -(c.get("last_advert") or 0))[0]))
                        await asyncio.sleep(3)
                    self.draw()
                    if self.screen == "map" and step == "map":
                        for _ in range(16):
                            await asyncio.sleep(0.5)
                            self.tiles.poll()
                            self.draw()
                    pygame.image.save(self.scr, os.path.join(self.tour, f"{tour_i + 1}-{step}.png"))
                    tour_i += 1
                    tour_t = time.time()
                    if tour_i >= len(steps):
                        self.running = False
            await asyncio.sleep(1 / 30 if (self.drag or getattr(self, "zoomanim", None)) else 0.05 if self.pcfg("perf_relaxed") == "on" else 0.02)
        pygame.quit()


def quiet_tty():
    """Stop keypresses on the console from echoing or sending Ctrl+C to us."""
    try:
        import termios
        fd = sys.stdin.fileno()
        attrs = termios.tcgetattr(fd)
        attrs[3] &= ~(termios.ECHO | termios.ICANON | termios.ISIG)
        termios.tcsetattr(fd, termios.TCSANOW, attrs)
    except Exception:
        pass


def _timed_draw(fn):
    """Time each full frame: feeds the health line and notes unusually slow frames."""
    def draw(self):
        t0 = time.perf_counter()
        scr0 = self.screen
        try:
            return fn(self)
        finally:
            ms = (time.perf_counter() - t0) * 1000
            fr = getattr(self, "_fr", None)
            if fr is not None:
                fr[0] += 1
                fr[1] += ms
                fr[2] = max(fr[2], ms)
            if ms > 250 and time.monotonic() - getattr(self, "_slow_t", 0) > 5:
                self._slow_t = time.monotonic()
                dlog("slow frame: %d ms on %s (layout=%s skin=%s theme=%s sheet=%s)" % (
                    ms, scr0, self.layout_name(), SKIN, self.theme, (self.sheet or {}).get("kind") if self.sheet else None))
    return draw


Dash.draw = _timed_draw(Dash.draw)


def main():
    quiet_tty()
    try:
        dash = Dash()
        asyncio.run(dash.run())
        code = getattr(dash.e, "quit_code", 0)
    except Exception:
        import traceback
        log("meshdash fatal:\n" + traceback.format_exc())
        raise
    sys.exit(code)


if __name__ == "__main__":
    main()

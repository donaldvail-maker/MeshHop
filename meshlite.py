#!/usr/bin/python3
"""MeshHop Lite: a small, fast Windows 3.1 style screen for slow, low-memory Pis (Pi Zero and similar).

Same radio core as the dashboard (messaging, contacts, updates), but a fixed 640x400 picture that is
stretched to the monitor, one bitmap font, no tiles, blur or animation, and it only redraws when
something changes. Mouse and keyboard. Switch with  /ui lite  (back with  /ui dashboard).
"""
import asyncio
import itertools
import json
import os
import sys
import math
import queue
import re
import textwrap
import threading
import time

os.environ.setdefault("PYGAME_HIDE_SUPPORT_PROMPT", "1")
import pygame  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import meshterm as core  # noqa: E402
import mapdata  # noqa: E402
from mapdl import MapDownloads  # noqa: E402

log, dlog, clean = core.log, core.dlog, core.clean

W, H = 1280, 720         # native 720p
GREY, WHITE, DGREY, BLACK = (192, 192, 192), (255, 255, 255), (128, 128, 128), (0, 0, 0)
NAVY, TEAL, RED, GREEN = (0, 0, 128), (0, 128, 128), (160, 0, 0), (0, 110, 0)
HI = (255, 255, 255)                                  # text on the blue title bars / selected rows (both looks)
FIELD, ACC, HOVER = WHITE, NAVY, (216, 216, 216)
EDGE_HI, EDGE_LO = WHITE, DGREY
TABS = ["Home", "Chat", "Channels", "Nodes", "Map", "Radio", "System"]
T_HOME, T_CHAT, T_CHAN, T_NODES, T_MAP, T_RADIO, T_SYS = range(7)
SUGGESTED = ["#public", "#test", "#mcmonday"]            # always listed under Channels; one click joins the ones the radio does not have yet
TYPES = {1: "Companion", 2: "Repeater", 3: "Room", 4: "Sensor"}
LOOK = "light"
LOOKS = ["light", "dark", "red"]
LOOK_NAMES = {"light": "Light", "dark": "Dark", "red": "Red night"}


def set_theme(look):
    """light = Windows 3.1 grey, dark = dark greys, red = night mode (black and red only, easy on night vision).
    Drawing reads these names at draw time, so switching is instant."""
    global GREY, WHITE, DGREY, BLACK, NAVY, RED, GREEN, FIELD, ACC, HOVER, EDGE_HI, EDGE_LO, HI, LOOK
    LOOK = look if look in LOOKS else "light"
    if LOOK == "dark":
        GREY, DGREY, BLACK, WHITE, HI = (52, 54, 60), (150, 152, 160), (232, 232, 236), (232, 232, 236), (255, 255, 255)
        NAVY, RED, GREEN = (28, 44, 120), (255, 112, 112), (110, 220, 130)
        FIELD, ACC, HOVER, EDGE_HI, EDGE_LO = (24, 25, 29), (130, 170, 255), (72, 75, 84), (92, 95, 104), (12, 12, 14)
    elif LOOK == "red":
        GREY, DGREY, BLACK, WHITE, HI = (24, 0, 0), (140, 0, 0), (255, 50, 50), (255, 50, 50), (255, 70, 70)
        NAVY, RED, GREEN = (80, 0, 0), (255, 140, 120), (220, 40, 40)
        FIELD, ACC, HOVER, EDGE_HI, EDGE_LO = (0, 0, 0), (255, 50, 50), (56, 0, 0), (110, 0, 0), (0, 0, 0)
    else:
        GREY, WHITE, DGREY, BLACK, HI = (192, 192, 192), (255, 255, 255), (128, 128, 128), (0, 0, 0), (255, 255, 255)
        NAVY, RED, GREEN = (0, 0, 128), (160, 0, 0), (0, 110, 0)
        FIELD, ACC, HOVER, EDGE_HI, EDGE_LO = WHITE, NAVY, (216, 216, 216), WHITE, DGREY
    map_colors()


def map_colors():
    mapdata.set_look(LOOK)


class Engine(core.App):
    """The radio engine without the curses screen."""

    def __init__(self):
        super().__init__(None)

    def draw(self):
        self.dirty = True

    def beep(self):
        self.dirty = True


def ago(ts):
    if not ts:
        return "-"
    d = max(0, time.time() - ts)
    return "%ds" % d if d < 90 else "%dm" % (d / 60) if d < 5400 else "%dh" % (d / 3600) if d < 172800 else "%dd" % (d / 86400)


NOGLYPH = re.compile("[\U00010000-\U0010ffff\u2190-\u21ff\u2300-\u23ff\u2600-\u27bf\u2b00-\u2bff\ufe00-\ufe0f\u200d]")   # emoji the bitmap font cannot draw


def lipo_pct(mv):
    if not mv:
        return None
    return max(0, min(100, int((mv - 3300) / 9.0)))


def miles(a, b, c, d):
    p = math.pi / 180
    h = math.sin((c - a) * p / 2) ** 2 + math.cos(a * p) * math.cos(c * p) * math.sin((d - b) * p / 2) ** 2
    return 3958.8 * 2 * math.asin(min(1, math.sqrt(h)))


def radio_info(e):
    """(freq MHz, bw, sf, cr, tx power) from the radio's own settings."""
    i = getattr(getattr(e, "mc", None), "self_info", None) or {}
    cfg = getattr(e, "radio_cfg", {}) or {}
    return (i.get("radio_freq") or cfg.get("freq"), i.get("radio_bw"), i.get("radio_sf"), i.get("radio_cr"), i.get("tx_power"))


class Lite:
    ROW = 20                      # text row height

    def __init__(self):
        pygame.display.init()
        pygame.font.init()
        flags = pygame.FULLSCREEN | pygame.SCALED if os.environ.get("MESHLITE_WINDOW") != "1" else pygame.SCALED
        try:
            self.win = pygame.display.set_mode((W, H), flags)
        except pygame.error:
            self.win = pygame.display.set_mode((W, H))
        pygame.display.set_caption("MeshHop Lite")
        pygame.key.set_repeat()           # no pygame auto-repeat: on a slow Pi it multiplies letters
        pygame.key.start_text_input()
        self.scr = pygame.Surface((W, H)).convert()
        fp = next((p for p in ("/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
                               "/usr/share/fonts/truetype/liberation/LiberationMono-Bold.ttf",
                               "/usr/share/fonts/truetype/freefont/FreeMonoBold.ttf") if os.path.exists(p)), None)
        if fp is None:
            fp = pygame.font.match_font("dejavusansmono,liberationmono,couriernew,monospace", bold=True)
        self.f = pygame.font.Font(fp, 15) if fp else pygame.font.Font(None, 20)
        self.fb = pygame.font.Font(fp, 54) if fp else pygame.font.Font(None, 70)
        self.cw = self.f.size("M")[0]
        self.e = Engine()
        self.tab = 0
        self.buttons = []            # (rect, action)
        self.bdraw = []              # (rect, label, action, on, colour, sub) for repainting one button
        self.hover = None
        self.pressed = None
        self.pump_t = time.monotonic()
        self.gap_max = 0.0
        self.gap_at = ""
        self.pspeed = {"normal": 1.0, "fast": 1.6, "faster": 2.2}.get(str(core.CFG.get("pointer_speed", "normal")).lower(), 1.0)
        self.warp_to = None
        self.last_move = 0.0
        self.running = True
        self.dirty = True
        self.nscroll = 0
        self.nsel = 0
        self.nsel_pk = None
        self.mscroll = 0
        self.hit_t = 0
        self.held = None                 # (key, next repeat time) for Backspace / arrows only
        self.text_budget = 0             # one typed letter per real key press
        self.down = set()                # keys physically down (a repeat of a key already down is not a new press)
        self.last_txt = ("", 0.0)
        self.dropped = 0
        self.loop_t = time.monotonic()
        self.pf = [0, 0.0, 0.0, time.time(), 0.0, 0]
        self.modal = None
        self.shot_before = None          # the screen you were on before System (for the problem report)
        set_theme(str(core.CFG.get("classic_look") or ("dark" if str(core.CFG.get("classic_dark", "off")).lower() in ("on", "1", "true", "yes") else "light")).lower())
        self.mfiles, self.mfiles_t = [], 0
        self.dls = MapDownloads(os.path.join(core.DATA_DIR, "maps"))       # offline map downloads (same queue as the dashboard)
        self.e.pre_update = self.dls.stop_for_update
        self.dls_t, self.mapsw, self.del_arm = 0.0, None, (None, 0.0)
        self.rset = None                           # the Radio settings sheet
        self.view_bbox, self._est = None, (None, 0)
        self.cpu_use, self._cpu_prev = [], {}
        self.part, self.last_min = False, ""
        self.tiles, self.tq, self.tpend = {}, queue.PriorityQueue(), set()      # tq items: (priority, number, (z, x, y))
        self.tseq = itertools.count()
        self.promoted = set()
        self.qrov, self.qr_cache = None, (None, None)
        self.minfo, self.mdots, self.press_pos = None, [], None
        self.search = {"dm": "", "ch": "", "nodes": ""}      # the search box above each list
        self.focus = None                  # which search box is being typed into (None = the message box)
        self.lscroll = {"dm": 0, "ch": 0}
        self.lkeep = False                 # scroll the list to show the selected row (after a key press)
        self.sugsel = None                 # a suggested channel (not on the radio yet) is selected
        self.keylog = str(core.CFG.get("lite_keylog", "off")).lower() in ("on", "1", "yes")      # troubleshooting: log every key event
        self.tile_cap = 48 if self.mem_total_mb() < 1000 else 80            # drawn tiles kept in memory (~200 KB each); the card cache makes a miss cheap
        self.tlabels, self._lab_cache, self._ltxt = {}, (None, []), {}     # map names, by tile
        self.fs = pygame.font.Font(fp, 12) if fp else pygame.font.Font(None, 16)
        self.fm = pygame.font.Font(fp, 19) if fp else pygame.font.Font(None, 24)
        self.mview = None                # [lat, lon, zoom]
        self.drag = None
        ncpu = os.cpu_count() or 1
        nproc = 0 if ncpu < 2 else 1                     # the main tile process; a second one comes and goes on demand
        for _ in range(max(1, nproc)):
            threading.Thread(target=self._tile_worker, args=(nproc > 0,), daemon=True, name="tiles").start()
        if ncpu >= 4:
            threading.Thread(target=self._tile_worker, args=(True, True), daemon=True, name="tiles-extra").start()
        dlog("lite map: %d tile process(es) on %d cpu(s)" % (nproc, ncpu))
        threading.Thread(target=self.map_warm, daemon=True, name="mapwarm").start()
        dlog("lite: start v%s screen %dx%d" % (core.VERSION, W, H))

    # ---- drawing helpers
    def t(self, x, y, txt, col=None, w=None):
        col = BLACK if col is None else col
        txt = NOGLYPH.sub("", clean(txt))
        if w:
            n = max(1, w // self.cw)
            if len(txt) > n:
                txt = txt[:n - 1] + "~"
        self.scr.blit(self.f.render(txt, False, col), (x, y))

    def bev(self, r, sunk=False, fill=None):
        fill = GREY if fill is None else fill
        r = pygame.Rect(r)
        pygame.draw.rect(self.scr, fill, r)
        a, b = (EDGE_LO, EDGE_HI) if sunk else (EDGE_HI, EDGE_LO)
        for i in range(2):
            pygame.draw.line(self.scr, a, (r.left + i, r.top + i), (r.right - 2 - i, r.top + i))
            pygame.draw.line(self.scr, a, (r.left + i, r.top + i), (r.left + i, r.bottom - 2 - i))
            pygame.draw.line(self.scr, b, (r.left + i, r.bottom - 1 - i), (r.right - 1 - i, r.bottom - 1 - i))
            pygame.draw.line(self.scr, b, (r.right - 1 - i, r.top + i), (r.right - 1 - i, r.bottom - 1 - i))

    def paint_button(self, ent, state=0):
        """state 0 normal, 1 pointer over it, 2 pressed."""
        r, label, action, on, col, sub = ent
        sunk = on or state == 2
        self.bev(r, sunk, HOVER if state == 1 else GREY)
        tw = self.f.size(clean(label))[0]
        dy = 1 if sunk else 0
        if sub:
            self.t(r.x + (r.w - tw) // 2 + dy, r.y + r.h // 2 - 16 + dy, label, col)
            sw = self.f.size(sub)[0]
            self.t(r.x + (r.w - sw) // 2 + dy, r.y + r.h // 2 + 2 + dy, sub, DGREY)
        else:
            self.t(r.x + (r.w - tw) // 2 + dy, r.y + (r.h - 18) // 2 + dy, label, col)

    def button(self, r, label, action, on=False, col=None, sub=None):
        col = BLACK if col is None else col
        r = pygame.Rect(r)
        ent = (r, label, action, on, col, sub)
        self.paint_button(ent, 1 if self.hover is not None and self.hover[0] == r else 0)
        self.buttons.append((r, action))
        self.bdraw.append(ent)

    def button_at(self, pos):
        for ent in reversed(self.bdraw):
            if ent[0].collidepoint(pos):
                return ent
        return None

    def repaint(self, ent, state):
        """Redraw one button and push just that rectangle to the screen (a few ms, not a whole frame)."""
        self.paint_button(ent, state)
        self.win.blit(self.scr, ent[0], ent[0])
        pygame.display.update(ent[0])

    def spawn(self, coro):
        """Run a coroutine on the radio engine's own thread (the screen thread never waits for radio work)."""
        asyncio.run_coroutine_threadsafe(coro, self.loop)

    def pump(self, label="?"):
        """Let SDL read the mouse (and move the hardware cursor) in the middle of a long draw."""
        now = time.monotonic()
        if (now - self.pump_t) * 1000 > self.gap_max:
            self.gap_max, self.gap_at = (now - self.pump_t) * 1000, label
        self.pump_t = now
        pygame.event.pump()

    def panel(self, r, title, col=None):
        col = NAVY if col is None else col
        r = pygame.Rect(r)
        self.bev(r)
        pygame.draw.rect(self.scr, col, (r.x + 3, r.y + 3, r.w - 6, 20))
        self.t(r.x + 8, r.y + 4, title, HI)
        inner = pygame.Rect(r.x + 3, r.y + 24, r.w - 6, r.h - 27)
        pygame.draw.rect(self.scr, FIELD, inner)
        return inner

    # ---- frame
    def draw(self):
        e = self.e
        s = self.scr
        self.buttons = []
        self.bdraw = []
        self.pump("start")
        s.fill(GREY)
        pygame.draw.rect(s, NAVY, (0, 0, W, 26))
        self.t(10, 4, "MeshHop Lite - " + TABS[self.tab], HI)
        self.t(W - 10 - 22 * self.cw, 4, time.strftime("%a %b %d  %I:%M %p"), HI)
        # pills, like the dashboard's top bar
        d = e.dev_info or {}
        cfg = getattr(e, "radio_cfg", {}) or {}
        pi = e.pi or {}
        pills = [(e.node_name if e.connected else "no radio", BLACK),
                 ("LINKED %s MHz" % (radio_info(e)[0] or "-") if e.connected else "NOT LINKED", GREEN if e.connected else RED)]
        has, _why = e.battery_state() if e.connected else (None, "")
        if self.usb_only():
            has = False
        if has is False:
            pills.append(("USB power", BLACK))
        else:
            pc = lipo_pct((e.stats or {}).get("battery_mv"))
            if pc is not None:
                pills.append(("BATT %d%%" % pc, GREEN if pc > 25 else RED))
        if pi.get("ip"):
            pills.append((pi["ip"], BLACK))
        x = 6
        for txt, col in pills:
            w = len(txt) * self.cw + 16
            self.bev((x, 30, w, 22), True)
            self.t(x + 8, 32, txt, col)
            x += w + 8
        # rail
        unread = {"dm": 0, "ch": 0}
        for c in e.convs.values():
            unread[c.kind if c.kind in unread else "dm"] += c.unread
        for i, n in enumerate(TABS):
            u = unread["dm"] if i == T_CHAT else unread["ch"] if i == T_CHAN else 0
            self.button((6, 58 + i * 66, 86, 60), n, ("tab", i), i == self.tab,
                        sub="F%d" % (i + 1) + (" (%d)" % u if u else ""))
        self.pump("header+rail")
        body = pygame.Rect(100, 58, W - 100 - 6, H - 58 - 32)
        [self.home, lambda b_: self.chats(b_, "dm"), lambda b_: self.chats(b_, "ch"), self.nodes, self.mapview, self.radio, self.system][self.tab](body)
        self.pump("body %s" % TABS[self.tab])
        # status bar
        self.bev((6, H - 28, W - 12, 24), True)
        st = e.status if time.time() - e.last_status_t < 8 else (
            "Radio OK  %s  %d nodes known" % (e.node_name, len(e.nodedb)) if e.connected else "Radio not connected")
        self.t(14, H - 25, st, BLACK if e.connected else RED, W - 44)
        if self.mapsw:
            self.draw_maps()
        if self.rset:
            self.draw_rset()
        if self.qrov:
            self.draw_qr()
        if self.modal:
            self.draw_modal()
        self.pump("statusbar+modal")
        self.draw_bridge()
        self.win.blit(self.scr, (0, 0))
        self.pump("blit")
        pygame.display.flip()
        self.pump("flip")

    def red_mode(self):
        """"bridge" while the Companion bridge is on, "remote" while a phone app is logged in through the remote API."""
        if self.e.bridge_on():
            return "bridge"
        rm = getattr(self.e, "remote", None)
        return "remote" if rm is not None and rm.active else ""

    def draw_bridge(self):
        """While the Companion bridge is on, MeshHop and the other app can't share the radio: a soft glowing red frame round
        the screen and a label in the middle that slowly fades in and out tell everyone at the screen that it is in use."""
        mode = self.red_mode()
        if not mode:
            return
        W, H = self.scr.get_size()
        t = time.time()
        pulse = 0.5 + 0.5 * math.sin(t * 1.6)                        # slow breathing, about 4 s a cycle
        n = 36
        glow = pygame.Surface((W, H), pygame.SRCALPHA)
        for i in range(n):                                          # strong at the edge, fading smoothly inward
            a = int((70 + 150 * pulse) * (1 - i / n) ** 2.2)
            pygame.draw.rect(glow, (255, 30, 30, max(0, min(255, a))), (i, i, W - 2 * i, H - 2 * i), 1)
        self.scr.blit(glow, (0, 0))
        peer = getattr(self.e, "bridge_peer", "")
        if mode == "remote":
            who = ", ".join(sorted(set(self.e.remote.active.values()))) or "a phone"
            l1 = "PHONE APP CONNECTED"
            l2 = "Remote session: %s" % who
            l3 = "MeshHop keeps running - please don't change settings on this screen"
        else:
            l1 = "COMPANION BRIDGE IN USE"
            l2 = ("App connected: " + peer) if peer else "Waiting for an app to connect"
            l3 = "MeshHop chat is paused - turn the bridge off on the System screen to use it"
        cw = self.cw
        w = max(len(l1) * 2, len(l2), len(l3)) * cw + 60
        h = 112
        tmp = pygame.Surface((w, h), pygame.SRCALPHA)
        pygame.draw.rect(tmp, (90, 0, 0, 255), (0, 0, w, h), border_radius=14)      # solid middle
        bc = (int(110 + 145 * pulse), int(25 + 45 * pulse), int(25 + 45 * pulse))      # only the border breathes
        pygame.draw.rect(tmp, bc, (0, 0, w, h), 4, border_radius=14)
        big = pygame.Surface((len(l1) * cw, 20), pygame.SRCALPHA)
        keep = self.scr
        self.scr = big
        self.t(0, 0, l1, (255, 235, 235))
        self.scr = keep
        big = pygame.transform.scale(big, (big.get_width() * 2, big.get_height() * 2))
        tmp.blit(big, ((w - big.get_width()) // 2, 8))
        tmp.blit(self.f.render(l2, False, (255, 220, 220)), ((w - len(l2) * cw) // 2, 58))
        tmp.blit(self.f.render(l3, False, (255, 190, 190)), ((w - len(l3) * cw) // 2, 80))
        self.scr.blit(tmp, ((W - w) // 2, (H - h) // 2))

    # ---- report / request dialogs
    def open_modal(self, kind):
        shot = self.shot_before if self.shot_before is not None else self.scr.copy()
        self.modal = {"kind": kind, "text": "", "shot": True, "msg": "", "busy": False, "img": shot}
        self.text_budget = 0

    def draw_modal(self):
        m = self.modal
        rep = m["kind"] == "report"
        r = pygame.Rect((W - 1000) // 2, (H - 500) // 2, 1000, 500)
        shade = pygame.Surface((W, H))
        shade.set_alpha(90)
        self.scr.blit(shade, (0, 0))
        self.buttons = []
        self.bdraw = []
        self.bev(r)
        pygame.draw.rect(self.scr, NAVY, (r.x + 3, r.y + 3, r.w - 6, 22))
        self.t(r.x + 10, r.y + 5, "Report a problem" if rep else "Request a feature", HI)
        self.t(r.x + 20, r.y + 40, "Sends MeshHop's logs and system details to the developer (no messages, contacts or passwords)." if rep
               else "Something you'd like MeshHop to do? It goes straight to the developer.", BLACK, r.w - 40)
        self.t(r.x + 20, r.y + 70, "What happened? (optional)" if rep else "Your idea", BLACK)
        inp = pygame.Rect(r.x + 20, r.y + 94, r.w - 40, 190)
        self.bev(inp, True, FIELD)
        n = max(10, (inp.w - 16) // self.cw)
        lines = []
        for para in (m["text"] + ("_" if int(time.time() * 2) % 2 == 0 else " ")).split("\n"):
            lines.extend(textwrap.wrap(para, n, break_long_words=True, drop_whitespace=False) or [""])
        rows = (inp.h - 12) // self.ROW
        for i, ln in enumerate(lines[-rows:]):
            self.t(inp.x + 8, inp.y + 6 + i * self.ROW, ln)
        self.t(inp.right - 14 * self.cw, inp.bottom + 4, "%d / 2000" % len(m["text"]), DGREY)
        y = inp.bottom + 28
        if rep:
            box = pygame.Rect(r.x + 20, y, 22, 22)
            self.bev(box, True, FIELD)
            if m["shot"]:
                self.t(box.x + 4, box.y + 1, "x", BLACK)
            self.t(box.right + 10, y + 2, "Attach a screenshot of the screen you were just on")
            self.buttons.append((pygame.Rect(r.x + 20, y, 620, 24), ("mshot",)))
            y += 34
        self.t(r.x + 20, y, "Needs internet. Enter = new line, Ctrl+Enter or Send sends, Esc cancels.", DGREY)
        if m["msg"]:
            self.t(r.x + 20, y + 26, m["msg"], RED if m.get("err") else GREEN, r.w - 40)
        self.button((r.right - 360, r.bottom - 56, 160, 40), "Sending..." if m["busy"] else "Send", ("msend",))
        self.button((r.right - 190, r.bottom - 56, 160, 40), "Close", ("mclose",))

    def _ltext(self, txt, font, col, halo):
        k = (txt, id(font), col, halo)
        v = self._ltxt.get(k)
        if v is None:
            if len(self._ltxt) > 600:
                self._ltxt.clear()
            t = font.render(txt, False, col)
            h = font.render(txt, False, halo)
            v = pygame.Surface((t.get_width() + 2, t.get_height() + 2), pygame.SRCALPHA)
            for dx, dy in ((0, 1), (2, 1), (1, 0), (1, 2)):
                v.blit(h, (dx, dy))
            v.blit(t, (1, 1))
            self._ltxt[k] = v
        return v

    def map_names(self, b, z, x0, y0):
        """Cities, road numbers, street names, rivers/lakes and landmarks over the tiles, without overlaps."""
        n = 1 << z
        sig = (z, round(x0), round(y0), len(self.tlabels), LOOK)
        cache = self._lab_cache
        if cache[0] != sig:
            cand = []
            for ty in range(int(y0 // 256), int((y0 + b.h) // 256) + 1):
                for tx in range(int(x0 // 256), int((x0 + b.w) // 256) + 1):
                    for txt, px, py, kind, rank in self.tlabels.get((z, tx % n, ty), ()):
                        sx, sy = b.x + tx * 256 + px - x0, b.y + ty * 256 + py - y0
                        if b.x + 4 < sx < b.right - 4 and b.y + 4 < sy < b.bottom - 4:
                            cand.append((rank, txt, sx, sy, kind))
            extras = ("ref", "street", "water", "airport", "poi", "peak", "park")
            cand.sort(key=lambda c: (c[4] in extras, c[0]))         # towns first, then road numbers, water, landmarks, streets
            placed, out, seen = [], [], {}
            halo = FIELD if LOOK == "light" else (0, 0, 0)
            wcol = {"light": (30, 80, 200), "dark": (110, 150, 255), "red": (210, 40, 40)}[LOOK]
            gcol = {"light": (20, 110, 20), "dark": (120, 210, 130), "red": (170, 30, 30)}[LOOK]
            for rank, txt, sx, sy, kind in cand:
                if len(out) >= 140:
                    break
                if kind in ("country", "region"):
                    font, col, txt = (self.fm if kind == "country" else self.f), (128, 0, 128) if LOOK == "light" else DGREY, txt.upper()
                elif kind in ("locality", "neighbourhood", "macrohood", "borough", "quarter", "suburb") or rank >= 100 or kind not in (
                        "ref", "street", "water", "airport", "poi", "peak", "park"):
                    font, col = (self.fm if rank < 150 else self.f if rank < 280 else self.fs), BLACK
                elif kind == "water":
                    font, col = self.fs, wcol
                elif kind == "park":
                    font, col = self.fs, gcol
                elif kind == "ref":
                    font, col = self.fs, BLACK
                elif kind == "street":
                    font, col = self.fs, DGREY if LOOK != "light" else (70, 70, 70)
                else:                                              # airport, hospital, peak ...
                    font, col = self.fs, BLACK
                    txt = {"airport": "+ ", "peak": "^ "}.get(kind, "") + txt
                key = (txt, kind)
                if any(abs(sx - px_) < 220 and abs(sy - py_) < 120 for px_, py_ in seen.get(key, ())):
                    continue                                       # the same name from the next tile over
                surf = self._ltext(txt[:28], font, col, halo)
                box = surf.get_rect(center=(int(sx), int(sy)))
                if not b.contains(box) or box.inflate(6, 2).collidelist(placed) >= 0:
                    continue
                placed.append(box.inflate(6, 2))
                seen.setdefault(key, []).append((sx, sy))
                out.append((surf, box.topleft, kind))
            self._lab_cache = (sig, out)
        for surf, pos, kind in self._lab_cache[1]:
            self.scr.blit(surf, pos)
        # scale bar, bottom left
        mpp = 156543.03392 * math.cos(math.radians(self.mview[0])) / (1 << z)
        for mi in (0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 50, 100, 200, 500, 1000):
            if mi * 1609.344 / mpp >= 90:
                break
        px = int(mi * 1609.344 / mpp)
        lab = ("%d ft" % round(mi * 5280, -1) if mi < 0.25 else "%g mi" % mi) + " (%s km)" % ("%g" % round(mi * 1.609344, 2))
        pygame.draw.rect(self.scr, FIELD, (b.x + 8, b.bottom - 36, max(px, len(lab) * self.fs.size("M")[0]) + 16, 28))
        pygame.draw.line(self.scr, BLACK, (b.x + 16, b.bottom - 14), (b.x + 16 + px, b.bottom - 14), 2)
        pygame.draw.line(self.scr, BLACK, (b.x + 16, b.bottom - 18), (b.x + 16, b.bottom - 10), 2)
        pygame.draw.line(self.scr, BLACK, (b.x + 16 + px, b.bottom - 18), (b.x + 16 + px, b.bottom - 10), 2)
        self.scr.blit(self.fs.render(lab, False, BLACK), (b.x + 16, b.bottom - 33))

    def placeholder(self, key):
        """A coarser tile that is already drawn, stretched to fill this tile's place."""
        z, x, y = key
        for k in (1, 2):
            ps = self.tiles.get((z - k, x >> k, y >> k))
            if ps is not None:
                size = 256 >> k
                try:
                    sub = ps.subsurface(((x & ((1 << k) - 1)) * size, (y & ((1 << k) - 1)) * size, size, size))
                    return pygame.transform.scale(sub, (256, 256))
                except (ValueError, pygame.error):
                    return None
        return None

    def qr_image(self, data, size):
        if self.qr_cache[0] == (data, size):
            return self.qr_cache[1]
        surf = None
        try:
            import qrcode
            q = qrcode.QRCode(border=2, error_correction=qrcode.constants.ERROR_CORRECT_L)
            q.add_data(data)
            q.make(fit=True)
            m = q.get_matrix()
            cell = max(1, size // len(m))
            surf = pygame.Surface((len(m) * cell, len(m) * cell))
            surf.fill((255, 255, 255))
            for yy, row in enumerate(m):
                for xx, v in enumerate(row):
                    if v:
                        surf.fill((0, 0, 0), (xx * cell, yy * cell, cell, cell))
        except Exception as ex:
            dlog("lite: QR code unavailable: %r" % (ex,))
        self.qr_cache = ((data, size), surf)
        return surf

    def draw_qr(self):
        """A contact QR code (mine or a node's): the phone app scans it with Add Contact > Scan QR Code."""
        q = self.qrov
        shade = pygame.Surface((W, H))
        shade.set_alpha(90)
        self.scr.blit(shade, (0, 0))
        self.buttons = [(pygame.Rect(0, 0, W, H), ("qrclose",))]
        r = pygame.Rect(240, 40, 800, 640)
        self.bev(r)
        pygame.draw.rect(self.scr, NAVY, (r.x + 3, r.y + 3, r.w - 6, 26))
        self.t(r.x + 10, r.y + 6, q["title"], HI, r.w - 20)
        img = self.qr_image(q["url"], 480)
        if img:
            self.scr.blit(img, (r.x + (r.w - img.get_width()) // 2, r.y + 40))
        else:
            self.t(r.x + 20, r.y + 200, "QR code library not installed", RED)
        tt = q["title"]
        cap = ("Phone: open the MeshHop app > add a Pi > scan this code" if tt.startswith("Pair the MeshHop") else
               "Phone: scan this code with the camera, then sign in" if tt.startswith("Sign in") else
               "Phone: MeshCore app > Add Contact > Scan QR Code")
        self.t(r.x + 16, r.y + 534, cap, BLACK, r.w - 32)
        if q.get("note"):
            self.t(r.x + 16, r.y + 560, q["note"], BLACK, r.w - 32)
        self.button((r.right - 150, r.bottom - 50, 130, 38), "Close", ("qrclose",))

    def my_pos(self):
        """Where I am for distances: the spot set with 'Set my spot' (my_location), else the radio's own position."""
        try:
            a, b_ = [float(x) for x in str(core.CFG.get("my_location", "")).split(",")]
            if a or b_:
                return a, b_
        except ValueError:
            pass
        try:
            st = self.e.settings_now()
            return float(st.get("lat") or 0), float(st.get("lon") or 0)
        except Exception:
            return 0.0, 0.0

    def map_choice(self):
        sw = self.mapsw
        if sw["region"] == 0 and self.view_bbox:
            w, s_, e_, n = self.view_bbox
            return "Area near %.2f, %.2f" % ((s_ + n) / 2, (w + e_) / 2), self.view_bbox
        return mapdata.REGIONS[max(0, sw["region"] - 1)]

    RS_BW = (7.8, 10.4, 15.6, 20.8, 31.25, 41.7, 62.5, 125.0, 250.0, 500.0)
    RS_FIELDS = (("name", "Node name"), ("freq", "Frequency (MHz)"), ("bw", "Bandwidth (kHz)"), ("sf", "Spread factor"),
                 ("cr", "Coding rate (4/x)"), ("tx_power", "TX power (dBm)"), ("path_hash", "Path hash (bytes)"))

    def rs_open(self):
        e = self.e
        if not e.connected:
            return e.set_status("Radio not connected")
        cur = e.settings_now()
        if cur.get("freq") is None:
            return e.set_status("The radio hasn't reported its settings yet")
        self.rset = {"cur": cur, "new": dict(cur), "focus": False, "confirm": False}
        dlog("lite: radio settings opened")

    def rs_step(self, key, d):
        n = self.rset["new"]
        if key == "freq":
            n["freq"] = round(max(300.0, min(960.0, float(n["freq"]) + d * 0.025)), 3)
        elif key == "freq_c":
            n["freq"] = round(max(300.0, min(960.0, float(n["freq"]) + d * 1.0)), 3)
        elif key == "bw":
            bws = self.RS_BW
            i = min(range(len(bws)), key=lambda j: abs(bws[j] - float(n["bw"])))
            n["bw"] = bws[max(0, min(len(bws) - 1, i + d))]
        elif key == "sf":
            n["sf"] = max(5, min(12, int(n["sf"]) + d))
        elif key == "cr":
            n["cr"] = max(5, min(8, int(n["cr"]) + d))
        elif key == "tx_power":
            n["tx_power"] = max(1, min(int(n.get("max_tx_power") or 30), int(n["tx_power"]) + d))
        elif key == "path_hash":
            n["path_hash"] = max(1, min(3, int(n["path_hash"]) + d))

    def rs_changes(self):
        c, n = self.rset["cur"], self.rset["new"]
        out = []
        for k, lab in self.RS_FIELDS:
            a, b = c.get(k), n.get(k)
            if (k == "name" and (a or "") != (b or "")) or (k != "name" and a is not None and abs(float(a) - float(b)) > 0.0005):
                out.append((k, lab, a, b))
        return out

    def draw_rset(self):
        rs = self.rset
        n = rs["new"]
        r = pygame.Rect(120, 40, 1040, 640)
        shade = pygame.Surface((W, H))
        shade.set_alpha(90)
        self.scr.blit(shade, (0, 0))
        self.buttons = []
        self.bdraw = []
        self.bev(r)
        pygame.draw.rect(self.scr, NAVY, (r.x + 3, r.y + 3, r.w - 6, 22))
        self.t(r.x + 10, r.y + 5, "Radio settings", HI)
        ch = self.rs_changes()
        if rs["confirm"]:
            self.t(r.x + 20, r.y + 44, "Send these changes to the radio?", BLACK)
            y = r.y + 80
            for k, lab, a, b in ch:
                self.t(r.x + 40, y, "%-20s %s  ->  %s" % (lab, a if k == "name" else ("%g" % a), b if k == "name" else ("%g" % b)), BLACK, r.w - 80)
                y += 28
            if any(k in ("freq", "bw", "sf", "cr") for k, *_ in ch):
                self.t(r.x + 20, y + 14, "Radio parameters changed: the radio will only hear nodes that use the SAME frequency,", RED, r.w - 40)
                self.t(r.x + 20, y + 40, "bandwidth, spread factor and coding rate. A wrong value cuts it off from the mesh until set back.", RED, r.w - 40)
            self.button((r.right - 360, r.bottom - 56, 160, 40), "Yes, apply", ("rsyes",), GREEN)
            self.button((r.right - 190, r.bottom - 56, 160, 40), "Back", ("rsback",))
            return
        self.t(r.x + 20, r.y + 36, "Change what you need, then press Apply. Nothing is sent until you confirm.", DGREY, r.w - 40)
        y = r.y + 70
        for key, lab in self.RS_FIELDS:
            self.t(r.x + 20, y + 10, lab, BLACK)
            box = pygame.Rect(r.x + 300, y, 300, 40)
            self.bev(box, True, FIELD)
            if key == "name":
                txt = (n["name"] or "") + ("_" if rs["focus"] and int(time.time() * 2) % 2 == 0 else "")
                self.t(box.x + 10, box.y + 10, txt, BLACK, box.w - 20)
                self.buttons.append((box, ("rsname",)))
                self.t(box.right + 14, y + 10, "click to type" if not rs["focus"] else "Enter when done", DGREY)
            else:
                v = n[key]
                self.t(box.x + 10, box.y + 10, ("%.3f" % v) if key == "freq" else ("%g" % v), BLACK, box.w - 20)
                coarse = key == "freq"
                if coarse:
                    self.button((box.right + 10, y, 50, 40), "<<", ("rsstep", "freq_c", -1))
                self.button((box.right + (66 if coarse else 10), y, 50, 40), "<", ("rsstep", key, -1))
                self.button((box.right + (122 if coarse else 66), y, 50, 40), ">", ("rsstep", key, 1))
                if coarse:
                    self.button((box.right + 178, y, 50, 40), ">>", ("rsstep", "freq_c", 1))
                if key == "tx_power" and n.get("max_tx_power"):
                    self.t(box.right + 130, y + 10, "max %s" % n["max_tx_power"], DGREY)
            if any(k == key for k, *_ in ch):
                self.t(r.x + 960, y + 10, "*", RED)
            y += 56
        self.button((r.x + 20, r.bottom - 56, 240, 40), "USA preset (910.525)", ("rspreset",))
        self.button((r.right - 360, r.bottom - 56, 160, 40), "Apply" if ch else "No changes", ("rsapply",), GREEN if ch else None)
        self.button((r.right - 190, r.bottom - 56, 160, 40), "Close", ("rsclose",))

    def draw_maps(self):
        """Offline maps: what is on this Pi (with progress), and a region to add."""
        sw = self.mapsw
        r = pygame.Rect(110, 56, 1060, 604)
        shade = pygame.Surface((W, H))
        shade.set_alpha(90)
        self.scr.blit(shade, (0, 0))
        self.buttons = []
        self.bdraw = []
        self.bev(r)
        pygame.draw.rect(self.scr, NAVY, (r.x + 3, r.y + 3, r.w - 6, 22))
        self.t(r.x + 10, r.y + 5, "Offline maps", HI)
        try:
            free, total = self.dls.disk()
            self.t(r.x + 20, r.y + 36, "Street maps stored on this Pi, so the map works with no internet.  Card: %s free of %s" % (
                mapdata.fmt_bytes(free), mapdata.fmt_bytes(total)), BLACK, r.w - 40)
        except Exception:
            free = 1 << 60
        self.t(r.x + 20, r.y + 70, "ON THIS PI", DGREY)
        rows = self.dls.listing()
        if not rows:
            self.t(r.x + 20, r.y + 96, "No offline maps yet. Pick a region below and press Download.", BLACK)
        rh = 50
        for i, row in enumerate(rows[:5]):
            y = r.y + 92 + i * rh
            self.t(r.x + 20, y, row["name"][:34], BLACK, 330)
            self.t(r.x + 20, y + 22, row["detail"][:46], DGREY, 380)
            st = row["state"]
            sx = r.x + 410
            if st in ("downloading", "measuring", "queued", "paused", "error", "starting", "finding", "measured"):
                if row.get("pct") is not None:
                    self.bar((sx, y + 2, 250, 16), row["pct"] / 100.0)
                self.t(sx, y + 22, row["msg"][:42], RED if st == "error" else DGREY, 330)
            else:
                self.t(sx, y + 4, "Ready  %s" % mapdata.fmt_bytes(row["size"]), GREEN)
            armed = self.del_arm[0] == row["path"] and time.time() - self.del_arm[1] < 4
            self.button((r.right - 130, y, 110, 40), "Sure?" if armed else "Delete", ("map_del", row["path"]), col=RED)
            if st in ("downloading", "measuring", "queued", "starting", "finding", "measured"):
                self.button((r.right - 250, y, 110, 40), "Pause", ("map_pause", row["path"]))
            elif st in ("paused", "error"):
                self.button((r.right - 250, y, 110, 40), "Resume", ("map_resume", row["path"]))
        y = r.bottom - 236
        pygame.draw.line(self.scr, DGREY, (r.x + 16, y - 8), (r.right - 16, y - 8))
        self.t(r.x + 20, y, "ADD A REGION", DGREY)
        name, bbox = self.map_choice()
        mz, dname = mapdata.DETAILS[sw["detail"]]
        for n, (lab, val, key) in enumerate((("Region", name, "region"), ("Detail", dname, "detail"))):
            x = r.x + 20 + n * 520
            self.t(x, y + 26, lab, BLACK)
            box = pygame.Rect(x, y + 50, 500, 40)
            self.bev(box, True, FIELD)
            self.t(box.x + 52, box.y + 10, val[:40], BLACK, box.w - 104)
            self.button((box.x + 3, box.y + 3, 38, 34), "<", ("mapsel", key, -1))
            self.button((box.right - 41, box.y + 3, 38, 34), ">", ("mapsel", key, 1))
        key = (tuple(bbox), mz)
        if self._est[0] != key:
            try:
                self._est = (key, mapdata.estimate_bytes(tuple(bbox), mz))
            except Exception:
                self._est = (key, 0)
        est = self._est[1]
        note = "Estimated download: about %s" % mapdata.fmt_bytes(est)
        if est > free:
            note += "  -  more than the free space!"
        self.t(r.x + 20, y + 100, note, RED if est > free else BLACK, 620)
        self.t(r.x + 20, y + 124, "Pause any time; it carries on after a restart. A world overview map comes with the first one.", DGREY, 800)
        if sw.get("msg"):
            self.t(r.x + 20, y + 156, sw["msg"], GREEN, 760)
        self.button((r.right - 330, y + 104, 150, 44), "Download", ("map_dl",))
        self.button((r.right - 170, y + 104, 150, 44), "Close", ("mapsclose",))
        self.t(r.x + 20, r.bottom - 22, mapdata.ATTRIBUTION[:120], DGREY, r.w - 40)

    def modal_send(self):
        m = self.modal
        if m["busy"]:
            return
        m["busy"], m["msg"], m["err"] = True, "Sending...", False
        e = self.e

        async def go():
            try:
                if m["kind"] == "report":
                    shot = None
                    if m["shot"] and m.get("img") is not None:
                        try:
                            shot = os.path.join(core.DATA_DIR, "reports", "screenshot.jpg")
                            os.makedirs(os.path.dirname(shot), exist_ok=True)
                            pygame.image.save(m["img"], shot)
                        except Exception as ex:
                            dlog("lite: report screenshot failed: %r" % (ex,))
                            shot = None
                    ok, msg = await e.send_report(m["text"].strip().replace("\n", " | "), shot=shot)
                else:
                    ok, msg = await e.send_request(m["text"].strip())
            except Exception as ex:
                ok, msg = False, "Could not send: %s" % ex
            m["busy"], m["msg"], m["err"] = False, msg, not ok
            if ok:
                m["text"] = ""
            self.dirty = True
        self.spawn(go())

    # ---- Home: tiles like the dashboard
    def home(self, b):
        e = self.e
        g, cols = 8, 3
        cw = (b.w - g * (cols - 1)) // cols
        rh = [190, 236, b.h - 190 - 236 - 2 * g]
        ys = [b.y, b.y + rh[0] + g, b.y + rh[0] + rh[1] + 2 * g]
        xs = [b.x + i * (cw + g) for i in range(cols)]
        st = e.stats or {}
        # row 1: clock, battery, signal
        i = self.panel((xs[0], ys[0], cw, rh[0]), "Clock")
        self.scr.blit(self.fb.render(time.strftime("%I:%M"), False, ACC), (i.x + 14, i.y + 12))
        self.t(i.x + 16, i.y + 90, time.strftime("%A, %B %d %Y"))
        self.t(i.x + 16, i.y + 114, "Pi up %s" % core.App.dur((e.pi or {}).get("uptime", 0)))
        i = self.panel((xs[1], ys[0], cw, rh[0]), "Power" if self.usb_only() else "Battery")
        has, _ = e.battery_state() if e.connected else (None, "")
        if self.usb_only():
            has = False
        pc = lipo_pct(st.get("battery_mv"))
        if has is False:
            self.t(i.x + 16, i.y + 16, "USB powered - no battery")
            mv = st.get("battery_mv")
            self.t(i.x + 16, i.y + 44, "Radio supply  %s" % ("%.2f V" % (mv / 1000.0) if mv else "-"), BLACK)
            pt, lv = e.pi_power(e.pi)
            self.t(i.x + 16, i.y + 70, "Pi input      " + pt, (GREEN, RED, RED)[lv])
            w, lv2, wy = e.power_overall()
            self.t(i.x + 16, i.y + 106, "Overall: " + w + ("  (%s)" % wy if wy else ""), (GREEN, RED, RED)[lv2])
        else:
            self.scr.blit(self.fb.render("%s%%" % (pc if pc is not None else "--"), False, GREEN if (pc or 0) > 25 else RED), (i.x + 14, i.y + 8))
            self.bar((i.x + 16, i.y + 90, i.w - 32, 18), (pc or 0) / 100)
            self.t(i.x + 16, i.y + 118, "%.2f V" % ((st.get("battery_mv") or 0) / 1000.0))
            pt, lv = e.pi_power(e.pi)
            self.t(i.x + 16, i.y + 142, "Pi input  " + pt, (GREEN, RED, RED)[lv])
        i = self.panel((xs[2], ys[0], cw, rh[0]), "Signal")
        nf = st.get("noise_floor")
        self.scr.blit(self.fb.render("%s" % (nf if nf is not None else "--"), False, ACC), (i.x + 14, i.y + 8))
        self.t(i.x + 16, i.y + 90, "dBm noise floor")
        if st.get("last_rssi") is not None:
            self.t(i.x + 16, i.y + 116, "last packet %s dBm  SNR %+.1f" % (st.get("last_rssi"), st.get("last_snr") or 0))
        self.pump("home row1")
        # row 2: messages (2 wide), nodes
        i = self.panel((xs[0], ys[1], cw * 2 + g, rh[1]), "Messages")
        rows = []
        for c in e.convs.values():
            for m in list(c.msgs)[-4:]:
                rows.append((m["ts"], c, m))
        rows.sort(key=lambda t: t[0])
        for n, (ts, c, m) in enumerate(rows[-9:]):
            who = "me" if m["dir"] == "out" else m["who"]
            self.t(i.x + 8, i.y + 6 + n * self.ROW, "%-5s %-14s %-12s %s" % (core.hm(ts, short=True), c.label[:14], clean(who)[:12], m["text"]),
                   GREEN if m["dir"] == "out" else BLACK, i.w - 16)
            self.buttons.append((pygame.Rect(i.x, i.y + 4 + n * self.ROW, i.w, self.ROW), ("openconv", c.key)))
        i = self.panel((xs[2], ys[1], cw, rh[1]), "Nodes")
        recent = [r for r in e.nodedb.values() if time.time() - (r.get("seen") or r.get("last_advert") or 0) < 86400]
        self.scr.blit(self.fb.render(str(len(recent)), False, ACC), (i.x + 14, i.y + 8))
        self.t(i.x + 16, i.y + 90, "heard in 24 hours")
        self.t(i.x + 16, i.y + 114, "%d known, %d repeaters" % (len(e.nodedb), sum(1 for r in e.nodedb.values() if r.get("type") == 2)))
        self.buttons.append((i, ("tab", 2)))
        self.pump("home row2")
        # row 3: radio, traffic, system
        d = e.dev_info or {}
        cfg = getattr(e, "radio_cfg", {}) or {}
        fq, bw, sf, cr, txp = radio_info(e)
        i = self.panel((xs[0], ys[2], cw, rh[2]), "Radio")
        for n, (k, v) in enumerate([("Board", d.get("model", "-")), ("Firmware", (d.get("ver") or "-").split("-")[0]),
                                    ("Freq", "%s MHz" % (("%.3f" % fq) if fq else "-")),
                                    ("Mode", "BW%s SF%s CR%s" % (bw or "?", sf or "?", cr or "?")), ("TX power", "%s dBm" % (txp or "?"))]):
            self.t(i.x + 12, i.y + 8 + n * self.ROW, "%-9s %s" % (k, v), BLACK, i.w - 20)
        i = self.panel((xs[1], ys[2], cw, rh[2]), "Traffic")
        up = st.get("uptime_secs") or 0
        duty = 100.0 * (st.get("tx_air_secs") or 0) / up if up else 0
        self.t(i.x + 12, i.y + 8, "received  %s" % st.get("recv", 0))
        self.t(i.x + 12, i.y + 8 + self.ROW, "sent      %s" % st.get("sent", 0))
        self.t(i.x + 12, i.y + 8 + 2 * self.ROW, "airtime   %.1f%%" % duty)
        self.t(i.x + 12, i.y + 8 + 3 * self.ROW, "flood %s/%s  direct %s/%s" % (st.get("flood_rx", 0), st.get("flood_tx", 0),
                                                                                 st.get("direct_rx", 0), st.get("direct_tx", 0)), BLACK, i.w - 20)
        self.sys_rect = pygame.Rect(xs[2], ys[2], cw, rh[2])
        self.home_sys(self.sys_rect)

    def home_sys(self, rect):
        """The System tile (version, temp, memory, IP, one bar per core). Redrawn on its own as the numbers change."""
        e = self.e
        i = self.panel(rect, "System")
        pi = e.pi or {}
        R = self.ROW
        self.t(i.x + 12, i.y + 8, "v%s  IP %s" % (core.VERSION, pi.get("ip") or "-"), BLACK, i.w - 24)
        tmp = pi.get("temp")
        ok = isinstance(tmp, (int, float))
        self.t(i.x + 12, i.y + 8 + R, "CPU temp %s C" % (round(tmp) if ok else "-"), RED if ok and tmp > 75 else (200, 120, 0) if ok and tmp > 65 else BLACK)
        mu, mt = pi.get("mem_used"), pi.get("mem_total")
        if mu is not None and mt:
            pc = 100.0 * mu / mt
            self.t(i.x + 12, i.y + 8 + 2 * R, "Memory %d/%d MB %d%%" % (mu, mt, pc), RED if pc > 90 else (200, 120, 0) if pc > 75 else BLACK, i.w - 24)
        else:
            self.t(i.x + 12, i.y + 8 + 2 * R, "Memory -")
        for n, u in enumerate(self.cpu_use[:4]):               # one bar per core
            y = i.y + 8 + (3 + n) * R
            self.t(i.x + 12, y, "Core %d" % n)
            self.bar((i.x + 12 + 8 * self.cw, y + 2, i.w - 40 - 14 * self.cw, R - 6), u / 100.0)
            self.t(i.right - 6 * self.cw - 12, y, "%3d%%" % u)

    def draw_part(self):
        """Repaint only the Home System tile (CPU bars) instead of the whole screen."""
        r = getattr(self, "sys_rect", None)
        if self.tab != 0 or self.modal or self.mapsw or self.rset or r is None:
            return
        self.home_sys(r)
        self.win.blit(self.scr, r.topleft, r)
        pygame.display.update(r)

    def bar(self, r, frac):
        r = pygame.Rect(r)
        self.bev(r, True, FIELD)
        pygame.draw.rect(self.scr, NAVY, (r.x + 2, r.y + 2, int((r.w - 4) * max(0, min(1, frac))), r.h - 4))

    # ---- Chat
    def search_box(self, r, key):
        """The search field above a list: click it, type, Esc clears."""
        foc = self.focus == key
        self.bev(r, True, FIELD)
        if foc:
            pygame.draw.rect(self.scr, ACC, r, 2)
        txt = self.search[key]
        n = max(1, (r.w - 16) // self.cw)
        if txt or foc:
            show = txt[-(n - 1):] if len(txt) >= n else txt
            self.t(r.x + 6, r.y + 4, show + ("_" if foc and int(time.time() * 2) % 2 == 0 else ""), BLACK)
        else:
            self.t(r.x + 6, r.y + 4, "Search", DGREY)
        self.buttons.append((r, ("focus", key)))

    def pick_conv(self, kind):
        """Make sure the selected conversation is of the kind this tab shows (direct or channel)."""
        e = self.e
        cur = e.order[e.sel] if e.order and 0 <= e.sel < len(e.order) else None
        if cur is not None and (cur.kind == "ch") == (kind == "ch"):
            self.lkeep = True
            return
        for i, c in enumerate(e.order):
            if (c.kind == "ch") == (kind == "ch"):
                e.sel = i
                self.mscroll = 0
                self.lkeep = True
                return

    def chats(self, b, kind="dm"):
        e = self.e
        chan = kind == "ch"
        lst = pygame.Rect(b.x, b.y, 300, b.h)
        self.bev(lst, True, FIELD)
        self.search_box(pygame.Rect(lst.x + 4, lst.y + 4, lst.w - 8, 24), kind)
        q = self.search[kind].lower()
        order = e.order
        R = self.ROW
        items = [(idx, c) for idx, c in enumerate(order) if (c.kind == "ch") == chan and (not q or q in c.label.lower())]
        have = {c.label.lstrip("#@").lower() for c in order if c.kind == "ch"}
        sugg = [n for n in SUGGESTED if chan and n.lstrip("#") not in have and (not q or q in n)]
        total = len(items) + len(sugg)
        rows = (lst.h - 36) // R
        cur = order[e.sel] if order and 0 <= e.sel < len(order) else None
        if self.lkeep:                                         # keep the selected row on screen after a key press / tab change
            pos = next((i for i, (idx, c) in enumerate(items) if idx == e.sel), None)
            if pos is not None:
                self.lscroll[kind] = max(0, min(max(0, total - rows), pos - rows // 2))
            self.lkeep = False
        first = self.lscroll[kind] = max(0, min(self.lscroll[kind], max(0, total - rows)))
        for i in range(first, min(total, first + rows)):
            y = lst.y + 32 + (i - first) * R
            if i < len(items):
                idx, c = items[i]
                on = idx == e.sel and self.sugsel is None
                if on:
                    pygame.draw.rect(self.scr, NAVY, (lst.x + 3, y, lst.w - 6, R))
                lab = c.label + (" (%d)" % c.unread if c.unread else "")
                self.t(lst.x + 8, y + 2, lab, HI if on else (RED if c.unread else BLACK), lst.w - 16)
                self.buttons.append((pygame.Rect(lst.x, y, lst.w, R), ("conv", idx)))
            else:
                nm = sugg[i - len(items)]
                on = self.sugsel == nm
                if on:
                    pygame.draw.rect(self.scr, NAVY, (lst.x + 3, y, lst.w - 6, R))
                self.t(lst.x + 8, y + 2, nm + " (not joined)", HI if on else DGREY, lst.w - 16)
                self.buttons.append((pygame.Rect(lst.x, y, lst.w, R), ("sugg", nm)))
        if not total:
            self.t(lst.x + 8, lst.y + 38, "No matches" if q else ("No channels yet" if chan else "No chats yet"), DGREY)
        msgs = pygame.Rect(b.x + 308, b.y, b.w - 308, b.h - 40)
        self.bev(msgs, True, FIELD)
        if self.sugsel and chan:
            self.t(msgs.x + 12, msgs.y + 12, "%s is not on the radio yet." % self.sugsel, BLACK)
            self.t(msgs.x + 12, msgs.y + 38, "Joining adds it to a free channel slot on the radio. Nothing is sent.", DGREY, msgs.w - 24)
            self.button((msgs.x + 12, msgs.y + 74, 200, 40), "Join %s" % self.sugsel, ("joinch",))
            return
        if cur is not None and (cur.kind == "ch") == chan:
            cw = max(10, (msgs.w - 16) // self.cw)
            lines = []
            for m in cur.msgs:
                who = "Me" if m["dir"] == "out" else m["who"]
                st = {"sent": " >", "ack": " >>", "FAIL": " !"}.get(m.get("st", ""), "")
                txt = "%s %s: %s%s" % (core.hm(m["ts"], short=True), who, m["text"], st)
                col = GREEN if m["dir"] == "out" else BLACK
                for ln in (textwrap.wrap(txt, cw, subsequent_indent="      ", break_long_words=True) or [""]):
                    lines.append((ln, col))
            rows_m = (msgs.h - 6) // R
            self.mscroll = max(0, min(self.mscroll, max(0, len(lines) - rows_m)))
            end = len(lines) - self.mscroll
            for i, (ln, col) in enumerate(lines[max(0, end - rows_m):end]):
                self.t(msgs.x + 8, msgs.y + 4 + i * R, ln, col)
            if cur.unread:
                cur.unread = 0
        inp = pygame.Rect(b.x + 308, b.bottom - 34, b.w - 308 - 92, 34)
        self.bev(inp, True, FIELD)
        buf = e.buf
        n = max(1, (inp.w - 16) // self.cw)
        show = buf[-(n - 1):] if len(buf) >= n else buf
        self.t(inp.x + 8, inp.y + 8, show + ("_" if self.focus is None and int(time.time() * 2) % 2 == 0 else " "))
        self.button((b.right - 84, b.bottom - 34, 84, 34), "Send", ("send",))
        self.buttons.append((inp, ("focus", None)))

    # ---- map: vector tiles drawn with plain fill/line commands, 1 pixel = 1 map pixel, no images
    def _spawn_tile_proc(self):
        import subprocess
        try:
            return subprocess.Popen([sys.executable, "-u", mapdata.__file__, "tilework", os.path.join(core.DATA_DIR, "maps")],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        except Exception as ex:
            dlog("lite map: cannot start tile process %r" % (ex,))
            return None

    @staticmethod
    def mem_total_mb():
        try:
            with open("/proc/meminfo") as f:
                return int(f.readline().split()[1]) // 1024
        except Exception:
            return 512

    @staticmethod
    def mem_avail_mb():
        try:
            with open("/proc/meminfo") as f:
                for ln in f:
                    if ln.startswith("MemAvailable:"):
                        return int(ln.split()[1]) // 1024
        except Exception:
            pass
        return 0

    def _tile_worker(self, use_proc, extra=False):
        """One thread per tile process (or, on a 1-core Pi, one thread that draws tiles itself).
        extra=True: a helper that only starts its process while tiles are piling up and memory is free,
        and gives the memory back after a minute of nothing to do."""
        proc = self._spawn_tile_proc() if use_proc and not extra else None
        fails, idle = 0, 0
        while True:
            if extra:
                if proc is None:
                    if self.tq.qsize() <= 8 or self.mem_avail_mb() < 150:
                        time.sleep(0.5)
                        continue
                    proc = self._spawn_tile_proc()
                    if proc is None:
                        time.sleep(30)
                        continue
                    dlog("lite map: extra tile process started (%d tiles waiting, %d MB free)" % (self.tq.qsize(), self.mem_avail_mb()))
                try:
                    _p, _n, (z, x, y) = self.tq.get(timeout=1)
                    idle = 0
                    if (z, x, y) in self.tiles:
                        continue
                except queue.Empty:
                    idle += 1
                    if idle >= 60:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                        proc = None
                        idle = 0
                        dlog("lite map: extra tile process stopped (idle)")
                    continue
            else:
                _p, _n, (z, x, y) = self.tq.get()
            if (z, x, y) in self.tiles:
                continue                           # drawn already (a background request that was promoted)
            surf = None
            try:
                rgb, labs = None, []
                if proc is not None:
                    try:
                        proc.stdin.write(("%s %d %d %d\n" % (LOOK, z, x, y)).encode())
                        n, nl = (int(v) for v in proc.stdout.readline().split())
                        got = b""
                        while len(got) < n + nl:
                            more = proc.stdout.read(n + nl - len(got))
                            if not more:
                                raise EOFError("tile process closed")
                            got += more
                        rgb = got[:n]
                        labs = json.loads(got[n:]) if nl else []
                        fails = 0
                    except Exception as ex:
                        fails += 1
                        dlog("lite map: tile process failed %r (%d)" % (ex, fails))
                        try:
                            proc.kill()
                        except Exception:
                            pass
                        proc = self._spawn_tile_proc() if fails < 3 else None      # then fall back to drawing in this thread
                        rgb = None
                if rgb is None:
                    hit = mapdata.find_tile(self.mfiles, z, x, y)
                    rgb, labs = mapdata.render(hit[0], z, hit[1], hit[2], hit[3], size=256, ss=1, extra=True) if hit else (b"", [])
                if rgb:
                    surf = pygame.image.frombytes(rgb, (256, 256), "RGB")
            except Exception as ex:
                dlog(f"lite map tile {z}/{x}/{y}: {ex!r}")
            if len(self.tiles) > self.tile_cap:
                old = next(iter(self.tiles))
                self.tiles.pop(old)
                self.tlabels.pop(old, None)
            self.tiles[(z, x, y)] = surf
            self.tlabels[(z, x, y)] = labs if surf is not None else []
            self.tpend.discard((z, x, y))
            wanted = _p == 0 or (z, x, y) in self.promoted
            self.promoted.discard((z, x, y))
            if wanted:
                self.dirty = True                      # background tiles don't force a redraw
            if self.tab != T_MAP:
                time.sleep(0.4)      # warming in the background: leave the pointer alone

    def mxy(self, lat, lon, z):
        n = 256 * (1 << z)
        return ((lon + 180) / 360 * n, (1 - math.asinh(math.tan(math.radians(max(-85, min(85, lat))))) / math.pi) / 2 * n)

    def mll(self, x, y, z):
        n = 256 * (1 << z)
        return math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / n)))), x / n * 360 - 180

    def cpu_tick(self):
        """Per-core CPU use (percent) since the last call, from /proc/stat."""
        try:
            now = {}
            with open("/proc/stat") as f:
                for ln in f:
                    if ln.startswith("cpu") and ln[3:4].isdigit():
                        p = ln.split()
                        v = [int(x) for x in p[1:9]]
                        now[int(p[0][3:])] = (sum(v), v[3] + v[4])       # total, idle (idle + iowait)
            use = []
            for c in sorted(now):
                if c in self._cpu_prev:
                    dt, di = now[c][0] - self._cpu_prev[c][0], now[c][1] - self._cpu_prev[c][1]
                    use.append(int(max(0, min(100, 100.0 * (dt - di) / dt))) if dt > 0 else 0)
                else:
                    use.append(0)
            self._cpu_prev = now
            pi = self.e.pi or {}
            sig = (round(pi.get("temp") or 0), int(pi.get("mem_used") or 0) // 4)
            if use != self.cpu_use or sig != getattr(self, "_sys_sig", None):
                self.cpu_use = use
                self._sys_sig = sig
                if self.tab == 0:
                    self.part = True
        except Exception as ex:
            dlog("lite: cpu_tick %r" % (ex,))

    def usb_only(self):
        return str(core.CFG.get("classic_usb", "off")).lower() in ("on", "1", "true", "yes")

    def map_home(self):
        """Where the map opens: this radio's position (or the middle of the first map) at a sensible zoom."""
        try:
            st = self.e.settings_now()
            lat, lon = float(st.get("lat") or 0), float(st.get("lon") or 0)
        except Exception:
            lat = lon = 0.0
        try:
            v = [float(p) for p in str(core.CFG.get("map_home") or "").split(",")]
            if len(v) == 3:
                return [v[0], v[1], int(v[2])]              # the spot you chose with Set home
        except ValueError:
            pass
        if os.environ.get("MESHLITE_VIEW"):                      # testing: "lat,lon,zoom"
            v = [float(p) for p in os.environ["MESHLITE_VIEW"].split(",")]
            return [v[0], v[1], int(v[2])]
        if not (lat or lon):
            bb = self.mfiles[0].bbox
            lat, lon = (bb[1] + bb[3]) / 2, (bb[0] + bb[2]) / 2
        return [lat, lon, min(10, max(m.maxzoom for m in self.mfiles))]

    def map_warm(self):
        """Background, shortly after start: queue the tiles the map will show first, so opening it is already drawn."""
        time.sleep(8)
        try:
            self.mfiles = mapdata.map_files(os.path.join(core.DATA_DIR, "maps"))
            self.mfiles_t = time.time()
            if not self.mfiles:
                return
            if self.mview is None:
                self.mview = self.map_home()
            lat, lon, z = self.mview
            z = max(2, min(max(m.maxzoom for m in self.mfiles), z))
            cx, cy = self.mxy(lat, lon, z)
            n = 1 << z
            t0 = time.time()
            q = 0
            for dy in (0, -1, 1, -2, 2):
                for dx in (0, -1, 1, -2, 2, -3, 3):
                    ty, tx = int(cy // 256) + dy, int(cx // 256) + dx
                    key = (z, tx % n, ty)
                    if 0 <= ty < n and key not in self.tiles and key not in self.tpend:
                        self.tpend.add(key)
                        self.tq.put((1, next(self.tseq), key))
                        q += 1
            dlog("lite map: warming %d tiles around %.3f,%.3f z%d" % (q, lat, lon, z))
        except Exception as ex:
            dlog("lite map warm: %r" % (ex,))

    def mapview(self, b):
        e = self.e
        if time.time() - self.mfiles_t > 10:
            try:
                self.mfiles = mapdata.map_files(os.path.join(core.DATA_DIR, "maps"))
            except Exception:
                self.mfiles = []
            self.mfiles_t = time.time()
            if self.dls.cur:                          # a download is adding tiles: look again for the ones that were missing
                for k in [k for k, v in self.tiles.items() if v is None]:
                    self.tiles.pop(k, None)
                    self.tpend.discard(k)
        self.bev(b, True, (128, 160, 255))
        if not self.mfiles:
            self.t(b.x + 16, b.y + 16, "No offline map on this Pi yet.", BLACK)
            self.t(b.x + 16, b.y + 42, "Press Maps to pick a region and download one.", BLACK)
            self.button((b.x + 16, b.y + 76, 200, 40), "Maps", ("mapsopen",))
            return
        if self.mview is None:
            self.mview = self.map_home()
        lat, lon, z = self.mview
        zmax = max(m.maxzoom for m in self.mfiles)
        z = max(2, min(zmax, z))
        self.mview[2] = z
        cx, cy = self.mxy(lat, lon, z)
        x0, y0 = cx - b.w / 2, cy - b.h / 2
        clip = self.scr.get_clip()
        self.scr.set_clip(b.inflate(-4, -4))
        n = 1 << z
        for ty in range(int(y0 // 256), int((y0 + b.h) // 256) + 1):
            for tx in range(int(x0 // 256), int((x0 + b.w) // 256) + 1):
                if not 0 <= ty < n:
                    continue
                key = (z, tx % n, ty)
                tl = self.tiles.get(key)
                px, py = b.x + tx * 256 - x0, b.y + ty * 256 - y0
                if tl is not None:
                    self.scr.blit(tl, (px, py))
                    self.tiles[key] = self.tiles.pop(key)            # recently used: last to be dropped
                elif key not in self.tiles:
                    ph = self.placeholder(key)                         # a stretched coarser tile until the sharp one arrives
                    if ph is not None:
                        self.scr.blit(ph, (px, py))
                    if key not in self.tpend:
                        self.tpend.add(key)
                        self.tq.put((0, next(self.tseq), key))
                    elif key not in self.promoted:
                        self.promoted.add(key)                         # was only a background request: now it is needed
                        self.tq.put((0, next(self.tseq), key))
        if self.tq.qsize() == 0 and not self.drag:                      # idle: draw the ring of tiles just outside the view
            t0x, t1x, t0y, t1y = int(x0 // 256) - 1, int((x0 + b.w) // 256) + 1, int(y0 // 256) - 1, int((y0 + b.h) // 256) + 1
            for ty in range(t0y, t1y + 1):
                for tx in range(t0x, t1x + 1):
                    if t0x < tx < t1x and t0y < ty < t1y:
                        continue
                    key = (z, tx % n, ty)
                    if 0 <= ty < n and key not in self.tiles and key not in self.tpend:
                        self.tpend.add(key)
                        self.tq.put((1, next(self.tseq), key))
        self.map_names(b, z, x0, y0)
        # nodes with a position, and this radio
        vis = []
        for r in e.nodedb.values():
            la, lo = r.get("adv_lat") or 0, r.get("adv_lon") or 0
            if not (la or lo):
                continue
            nx, ny = self.mxy(la, lo, z)
            sx, sy = b.x + nx - x0, b.y + ny - y0
            if b.x < sx < b.right and b.y < sy < b.bottom:
                vis.append((sx, sy, r, e.is_fav(r.get("public_key", ""))))
        vis.sort(key=lambda v: not v[3])                       # favourites first, so they win the label space
        self.mdots = [(sx, sy, r.get("public_key", "")) for sx, sy, r, fav in vis]
        # names for every visible dot: each label is spaced away from the others, with a line back to its dot
        labels = []
        if not self.drag:                                       # (not while panning: keep that smooth on a Zero)
            keep = [pygame.Rect(b.right - 112, b.y + 4, 110, 286), pygame.Rect(b.x + 4, b.bottom - 40, 160, 38)]
            if self.minfo:
                keep.append(pygame.Rect(b.x + 10, b.bottom - 238, 330, 228))
            allnames = str(core.CFG.get("map_names", "few")).lower() == "all"
            obst = keep + ([pygame.Rect(int(sx) - 10, int(sy) - 10, 20, 20) for sx, sy, r, fav in vis] if allnames else [])
            for sx, sy, r, fav in vis[:160]:
                name = NOGLYPH.sub("", clean(r.get("adv_name") or "")).strip()[:14]
                if not name:
                    continue
                if not allnames and not (fav and z >= 9 or (z >= 12 and len(labels) < 12)):
                    continue                                    # default: names only for favourites (and a few when zoomed right in)
                bw, bh = len(name) * self.cw + 4, 18
                done = False
                for dist in ((13, 30, 52, 80, 112) if allnames else (12,)):
                    for ux, uy in (((1, 0), (-1, 0), (0, -1), (0, 1), (1, -1), (-1, -1), (1, 1), (-1, 1)) if allnames else ((1, 0),)):
                        box = pygame.Rect(0, 0, bw, bh)
                        box.center = (int(sx + ux * (dist + bw / 2 * abs(ux))), int(sy + uy * (dist + bh / 2 * abs(uy) + (4 if uy else 0))))
                        if b.contains(box) and box.inflate(4, 2).collidelist(obst) < 0:
                            obst.append(box.inflate(4, 2))
                            labels.append((box, name, dist > 14, (int(sx), int(sy))))
                            done = True
                            break
                    if done:
                        break
            for box, name, far, c_ in labels:                    # lines first, so dots and names sit on top of them
                if far:
                    px = min(max(c_[0], box.x), box.right)
                    py = min(max(c_[1], box.y), box.bottom)
                    pygame.draw.line(self.scr, BLACK, c_, (px, py), 1)
        for sx, sy, r, fav in vis:
            col = {1: (0, 0, 200), 2: (0, 130, 0), 3: (160, 0, 160), 4: (200, 120, 0)}.get(r.get("type", 1), BLACK)
            rad = (8 if fav else 6) + (1 if z >= 11 else 0)
            c_ = (int(sx), int(sy))
            pygame.draw.circle(self.scr, BLACK, c_, rad + 2)          # dark outline, white ring, solid colour: easy to see on any map
            pygame.draw.circle(self.scr, WHITE, c_, rad + 1)
            pygame.draw.circle(self.scr, col, c_, rad - 1)
            if r.get("public_key") == self.minfo:
                pygame.draw.circle(self.scr, (255, 220, 0), c_, rad + 5, 3)       # the dot whose info is open
        for box, name, far, c_ in labels:
            pygame.draw.rect(self.scr, FIELD, box)
            pygame.draw.rect(self.scr, BLACK, box, 1)
            self.t(box.x + 2, box.y + 1, name, BLACK)
        try:
            ml, mo = self.my_pos()
            if ml or mo:
                nx, ny = self.mxy(ml, mo, z)
                sx, sy = b.x + nx - x0, b.y + ny - y0
                pygame.draw.polygon(self.scr, RED, [(sx, sy - 6), (sx + 6, sy), (sx, sy + 6), (sx - 6, sy)])
                pygame.draw.polygon(self.scr, WHITE, [(sx, sy - 6), (sx + 6, sy), (sx, sy + 6), (sx - 6, sy)], 1)
        except Exception:
            pass
        cx_, cy_ = b.centerx, b.centery                         # the centre mark: "My spot" sets my location here
        pygame.draw.line(self.scr, BLACK, (cx_ - 8, cy_), (cx_ + 8, cy_), 1)
        pygame.draw.line(self.scr, BLACK, (cx_, cy_ - 8), (cx_, cy_ + 8), 1)
        self.scr.set_clip(clip)
        self.button((b.right - 46, b.y + 8, 38, 34), "+", ("mzoom", 1))
        self.button((b.right - 46, b.y + 48, 38, 34), "-", ("mzoom", -1))
        self.button((b.right - 46, b.y + 88, 38, 34), "o", ("mcenter",))
        self.button((b.right - 106, b.y + 128, 98, 34), "Set home", ("msethome",))
        self.button((b.right - 106, b.y + 168, 98, 34), "Maps", ("mapsopen",))
        self.button((b.right - 106, b.y + 248, 98, 34), "My spot", ("msetme",))
        self.button((b.right - 106, b.y + 208, 98, 34), "Names: " + ("All" if str(core.CFG.get("map_names", "few")).lower() == "all" else "Few"), ("mapnames",))
        try:
            w_, n_ = self.mll(x0, y0, z)[::-1]
            e_, s_ = self.mll(x0 + b.w, y0 + b.h, z)[::-1]
            self.view_bbox = (round(w_, 4), round(s_, 4), round(e_, 4), round(n_, 4))
        except Exception:
            self.view_bbox = None
        ct = e.nodedb.get(self.minfo) if self.minfo else None
        if ct:
            pk = ct.get("public_key", "")
            la, lo = ct.get("adv_lat") or 0, ct.get("adv_lon") or 0
            try:
                ml, mo = self.my_pos()
            except Exception:
                ml = mo = 0
            hops = ct.get("out_path_len")
            lines = [clean(ct.get("adv_name") or pk[:8]) + "  (" + TYPES.get(ct.get("type", 1), "?") + ")",
                     "Heard " + ago(ct.get("seen") or ct.get("last_advert")),
                     ("%.1f mi away" % miles(ml, mo, la, lo)) if (ml or mo) and (la or lo) else "Distance unknown",
                     "Route: " + ("direct" if hops == 0 else "%d hops" % hops if isinstance(hops, int) and hops > 0 else "flood / unknown"),
                     "%.4f, %.4f" % (la, lo), "Key " + pk[:16]]
            pr = pygame.Rect(b.x + 10, b.bottom - 238, 330, 228)
            self.bev(pr)
            pygame.draw.rect(self.scr, NAVY, (pr.x + 3, pr.y + 3, pr.w - 6, 22))
            self.t(pr.x + 8, pr.y + 5, lines[0], HI, pr.w - 16)
            for i, ln in enumerate(lines[1:]):
                self.t(pr.x + 10, pr.y + 32 + i * 22, ln, BLACK, pr.w - 20)
            self.button((pr.x + 10, pr.bottom - 74, 150, 30), "Message", ("mapmsg", pk))
            self.button((pr.x + 170, pr.bottom - 74, 150, 30), "Favorite: " + ("Yes" if e.is_fav(pk) else "No"), ("mapfav", pk))
            self.button((pr.x + 10, pr.bottom - 38, 150, 30), "QR code", ("qrnode2", pk))
            self.button((pr.x + 170, pr.bottom - 38, 150, 30), "Close", ("mapclose",))
        self.buttons.append((b, ("mapdrag",)))          # (checked first-last, so the buttons above still win)
        self.buttons.insert(0, self.buttons.pop())

    def nodes(self, b):
        e = self.e
        try:
            ml, mo = self.my_pos()
        except Exception:
            ml = mo = 0.0
        recs = sorted(e.nodedb.values(), key=lambda r: -(r.get("seen") or r.get("last_advert") or 0))
        q = self.search["nodes"].lower()
        if q:
            recs = [r for r in recs if q in (clean(r.get("adv_name") or "") + " " + r.get("public_key", "")[:12] + " " + TYPES.get(r.get("type", 1), "")).lower()]
        self.bev(b, True, FIELD)
        self.search_box(pygame.Rect(b.x + 6, b.y + 4, 420, 24), "nodes")
        self.t(b.x + 440, b.y + 8, "%d of %d nodes" % (len(recs), len(e.nodedb)), DGREY)
        R = self.ROW
        cx = [b.x + 10, b.x + 10 + 36 * self.cw, b.x + 10 + 48 * self.cw, b.x + 10 + 57 * self.cw, b.x + 10 + 68 * self.cw]
        for x_, h_ in zip(cx, ("Name", "Type", "Heard", "Distance", "Fav")):
            self.t(x_, b.y + 34, h_, DGREY)
        rows = (b.h - 108) // R
        self.nscroll = max(0, min(self.nscroll, max(0, len(recs) - rows)))
        for i, r in enumerate(recs[self.nscroll:self.nscroll + rows]):
            if i % 8 == 7:
                self.pump()
            y = b.y + 56 + i * R
            pk = r.get("public_key", "")
            on = self.nscroll + i == self.nsel
            if on:
                pygame.draw.rect(self.scr, NAVY, (b.x + 3, y, b.w - 6, R))
            la, lo = r.get("adv_lat") or 0, r.get("adv_lon") or 0
            dist = "%.1f mi" % miles(ml, mo, la, lo) if (ml or mo) and (la or lo) else "-"
            fg = HI if on else BLACK
            for x_, v_ in zip(cx, (clean(r.get("adv_name") or pk[:8]), TYPES.get(r.get("type", 1), "?"),
                                   ago(r.get("seen") or r.get("last_advert")), dist, "*" if e.is_fav(pk) else "")):
                self.t(x_, y + 2, v_, fg, 35 * self.cw if x_ == cx[0] else None)
            self.buttons.append((pygame.Rect(b.x, y, b.w, R), ("node", self.nscroll + i, pk)))
        self.t(b.right - 26 * self.cw, b.y + 34, "Double-click = message", DGREY)
        sel = e.nodedb.get(self.nsel_pk) if self.nsel_pk else None
        self.t(b.x + 10, b.bottom - 32, ("Selected: " + clean(sel.get("adv_name") or self.nsel_pk[:8])) if sel else "Click a node to select it", DGREY, 400)
        self.button((b.right - 150, b.bottom - 42, 140, 36), "QR code", ("qrnode",))

    def radio(self, b):
        e = self.e
        d = e.dev_info or {}
        cfg = getattr(e, "radio_cfg", {}) or {}
        rows = [("Radio", "connected" if e.connected else "NOT connected"), ("Node name", e.node_name),
                ("Board", d.get("model", "-")), ("Firmware", d.get("ver", "-")),
                ("Frequency", "%s MHz" % (radio_info(e)[0] or "-")), ("Bandwidth", "%s kHz" % (radio_info(e)[1] or "-")),
                ("Spread factor", radio_info(e)[2] or "-"), ("Coding rate", radio_info(e)[3] or "-"), ("TX power", "%s dBm" % (radio_info(e)[4] or "-")), ("Nodes", "%d known, %d on the radio" % (len(e.nodedb), len(e.radio_contacts()) if e.mc else 0)),
                ]
        self.bev(b, True, FIELD)
        for i, (k, v) in enumerate(rows):
            self.t(b.x + 16, b.y + 14 + i * 26, "%-14s %s" % (k, v))
        self.button((b.x + 16, b.bottom - 52, 180, 40), "Flood advert", ("advert",))
        self.button((b.x + 206, b.bottom - 52, 180, 40), "Zero-hop advert", ("advert0",))
        self.button((b.x + 396, b.bottom - 52, 180, 40), "My QR code", ("qrme",))
        self.button((b.x + 586, b.bottom - 52, 200, 40), "Radio settings", ("rsopen",))

    def system(self, b):
        e = self.e
        pi = e.pi or {}
        up = e.update or {}
        try:
            model = open("/proc/device-tree/model").read().strip("\x00\n ")
        except OSError:
            model = "-"
        rows = [("Version", core.VERSION), ("Pi", model), ("IP address", pi.get("ip") or "-"),
                ("CPU temp", "%s C" % (round(pi["temp"]) if isinstance(pi.get("temp"), (int, float)) else "-")), ("Uptime", core.App.dur(pi.get("uptime", 0))),
                ("Update", up.get("msg") or up.get("state") or "-")]
        self.bev(b, True, FIELD)
        for i, (k, v) in enumerate(rows):
            self.t(b.x + 16, b.y + 14 + i * 26, "%-14s %s" % (k, v), BLACK, b.w - 32)
        y = b.bottom - 52
        self.button((b.x + 16, y, 190, 40), "Check update", ("upcheck",))
        self.button((b.x + 216, y, 190, 40), "Install update", ("upinstall",))
        self.button((b.x + 416, y, 210, 40), "Full dashboard", ("dash",))
        self.button((b.x + 636, y, 160, 40), "Reboot Pi", ("reboot",), col=RED)
        if core.LAUNCHER:
            self.button((b.x + 806, y, 220, 40), "Quit to launcher", ("quitl",))
        self.button((b.x + 16, y - 52, 250, 40), "Report a problem", ("report",))
        self.button((b.x + 536, y - 52, 250, 40), "Pointer: %s" % str(core.CFG.get("pointer_speed", "normal")).capitalize(), ("pspeed",))
        self.button((b.x + 276, y - 52, 250, 40), "Request a feature", ("request",))
        af = str(core.CFG.get("auto_fav", "yes")).lower() not in ("no", "off", "0", "false")
        self.button((b.x + 16, y - 104, 250, 40), "Auto-favorite: %s" % ("On" if af else "Off"), ("autofav",))
        self.button((b.x + 276, y - 104, 250, 40), "Power: %s" % ("USB only" if self.usb_only() else "Battery"), ("usb",))
        self.button((b.x + 536, y - 104, 250, 40), "Look: %s" % LOOK_NAMES[LOOK], ("look",))
        aw = e.away if isinstance(getattr(e, "away", None), dict) else {}
        if not e.away_busy and time.time() - getattr(e, "away_t", 0) > 6:
            e.away_t = time.time()
            self.spawn(e.away_cmd("status"))
        if e.away_busy:
            tl, tn = "Tailscale: working", e.away_msg or "Working on it..."
        elif not aw.get("installed"):
            tl, tn = "Tailscale: Set up", "Remote access over Tailscale is not set up on this Pi."
        elif aw.get("state") == "Running":
            tl, tn = "Tailscale: On", "Tailscale: %s  (%s)  - SSH, companion 5000 reachable from your tailnet" % ((aw.get("ips") or ["-"])[0], (aw.get("dns") or "").split(".")[0] or "-")
        elif aw.get("auth_url"):
            tl, tn = "Tailscale: Sign in", "Tap Tailscale to show a sign-in QR code, scan it with your phone."
        else:
            tl, tn = "Tailscale: Off", "Tailscale is installed but turned off."
        self.button((b.x + 536, y - 156, 250, 40), tl, ("tailscale",))
        self.t(b.x + 16, b.y + 172, tn, BLACK, b.w - 32)
        ro = str(core.CFG.get("remote_api", "off")).lower() in ("on", "yes", "true", "1")
        rm = getattr(e, "remote", None)
        self.button((b.x + 796, y - 156, 250, 40), "Phone app: %s" % ("On" if ro else "Off"), ("remoteapi",))
        if ro:
            self.button((b.x + 796, y - 104, 250, 40), "Pair phone (QR)", ("remotepair",))
            self.button((b.x + 796, y - 52, 250, 40), "Pair read-only", ("remotepairro",))
            npd = len(rm.paired()) if rm else 0
            if npd:
                self.button((b.x + 796, y - 208, 250, 40), "Forget %d app%s" % (npd, "" if npd == 1 else "s"), ("remoteforget",), col=RED)
            host = ((aw.get("dns") or "") if aw.get("state") == "Running" and aw.get("public") else "") or "%s:%s" % ((e.pi or {}).get("ip") or "-", core.CFG.get("remote_port", 8765))
            self.t(b.x + 16, b.y + 250, "Phone app: %s   %d paired%s" % (host, npd, ("   (%s)" % rm.error) if rm and rm.error else ""), BLACK, b.w - 32)
        bo = e.bridge_on()
        self.button((b.x + 16, y - 156, 250, 40), "Companion bridge: %s" % ("On" if bo else "Off"), ("bridge",))
        if bo:
            self.t(b.x + 16, b.y + 224, "Apps: connect by IP to %s port %s%s. MeshHop chat is paused." % ((e.pi or {}).get("ip") or "-", core.CFG.get("bridge_port", 5000), ("  (connected: %s)" % e.bridge_peer) if getattr(e, "bridge_peer", "") else ""), BLACK, b.w - 32)

    # ---- input
    # ---- input
    def act(self, a):
        e = self.e
        k = a[0]
        if k == "tab":
            if a[1] == T_SYS and self.tab != T_SYS:
                self.shot_before = self.scr.copy()      # what you were just looking at, for a problem report
            self.tab = a[1]
            self.focus = None
            if self.tab in (T_CHAT, T_CHAN):
                self.pick_conv("ch" if self.tab == T_CHAN else "dm")
        elif k == "autofav":
            on = str(core.CFG.get("auto_fav", "yes")).lower() not in ("no", "off", "0", "false")
            core.save_override({"auto_fav": "no" if on else "yes"})
            e.set_status("Auto-favorite: " + ("Off" if on else "On"))
        elif k == "pspeed":
            order = ["normal", "fast", "faster"]
            cur = str(core.CFG.get("pointer_speed", "normal")).lower()
            nxt = order[(order.index(cur) + 1) % 3] if cur in order else "fast"
            core.save_override({"pointer_speed": nxt})
            self.pspeed = {"normal": 1.0, "fast": 1.6, "faster": 2.2}[nxt]
            e.set_status("Pointer speed: " + nxt)
        elif k == "look":
            nxt = LOOKS[(LOOKS.index(LOOK) + 1) % len(LOOKS)]
            core.save_override({"classic_look": nxt})
            set_theme(nxt)
            self.tiles.clear()
            self.tlabels.clear()
            self.tpend.clear()
            dlog("lite: look %s" % nxt)
        elif k == "usb":
            core.save_override({"classic_usb": "off" if self.usb_only() else "on"})
            dlog("lite: usb-only power %s" % ("on" if self.usb_only() else "off"))
        elif k == "report":
            self.open_modal("report")
        elif k == "request":
            self.open_modal("request")
        elif k == "mshot":
            self.modal["shot"] = not self.modal["shot"]
        elif k == "msend":
            self.modal_send()
        elif k == "mclose":
            self.modal = None
        elif k == "openconv":
            if a[1] in e.convs and e.convs[a[1]] in e.order:
                e.sel = e.order.index(e.convs[a[1]])
                self.tab = T_CHAN if e.convs[a[1]].kind == "ch" else T_CHAT
            else:
                self.tab = T_CHAT
            self.mscroll = 0
            self.sugsel = None
        elif k == "conv":
            e.sel = a[1]
            self.mscroll = 0
            self.sugsel = None
            self.focus = None
        elif k == "sugg":
            self.sugsel = a[1]
            self.focus = None
        elif k == "joinch" and self.sugsel:
            self.spawn(e.command("/join " + self.sugsel))
            self.sugsel = None
        elif k == "focus":
            self.focus = a[1]
        elif k == "send":
            self.submit()
        elif k == "node":
            self.nsel = a[1]
            self.nsel_pk = a[2]
            if time.time() - self.hit_t < 0.5:       # double click
                self.open_dm(a[2])
            self.hit_t = time.time()
        elif k == "mzoom" and self.mview:
            self.mview[2] += a[1]
        elif k == "mcenter":
            self.mview = None
        elif k == "msethome" and self.mview:
            lat, lon, z = self.mview
            core.save_override({"map_home": "%.5f,%.5f,%d" % (lat, lon, z)})
            dlog("lite map: home set to %.5f,%.5f z%d" % (lat, lon, z))
            e.set_status("Map home set here (zoom %d). The map opens here; the o button returns to it." % z)
        elif k == "mapmsg":
            self.minfo = None
            self.open_dm(a[1])
        elif k == "mapfav":
            rec = e.nodedb.get(a[1]) or {}
            e.toggle_fav(a[1], clean(rec.get("adv_name") or a[1][:8]))
        elif k == "msetme" and self.mview:
            lat, lon, z = self.mview
            core.save_override({"my_location": "%.5f,%.5f" % (lat, lon)})
            e.self_loc = (lat, lon)
            dlog("lite map: my location set to %.5f,%.5f" % (lat, lon))
            e.set_status("My location set to the map centre (%.4f, %.4f). Distances use it." % (lat, lon))
        elif k == "mapnames":
            allv = str(core.CFG.get("map_names", "few")).lower() == "all"
            core.save_override({"map_names": "few" if allv else "all"})
            e.set_status("Map names: " + ("few (favourites)" if allv else "all, spaced with lines"))
        elif k == "remoteapi":
            on = str(core.CFG.get("remote_api", "off")).lower() in ("on", "yes", "true", "1")
            core.save_override({"remote_api": "off" if on else "on"})
            aw = e.away if isinstance(getattr(e, "away", None), dict) else {}
            if aw.get("state") == "Running":
                self.spawn(e.away_cmd("refunnel"))
            e.set_status("Phone app " + ("off" if on else "on: tap Pair phone, scan the QR in the MeshHop app"))
        elif k in ("remotepair", "remotepairro"):
            rm = getattr(e, "remote", None)
            if rm:
                ro = k == "remotepairro"
                aw = e.away if isinstance(getattr(e, "away", None), dict) else {}
                ip = (e.pi or {}).get("ip") or ""
                port = core.CFG.get("remote_port", 8765)
                host = (aw.get("dns") or "") if aw.get("state") == "Running" and aw.get("public") else ""
                code = rm.new_pair_code("read" if ro else "full")
                url = "meshterm://pair?code=%s&lan=%s:%s" % (code, ip, port) + ("&host=" + host if host else "")
                self.qrov = {"title": "Pair the MeshHop app%s (valid 10 min)" % (" - READ ONLY" if ro else ""), "url": url,
                             "note": "Code: %s   (%s)" % (code, "read-only" if ro else "full access")}
        elif k == "remoteforget":
            rm = getattr(e, "remote", None)
            if rm:
                rm.forget_all()
                e.set_status("All paired phone apps forgotten")
        elif k == "tailscale":
            aw = e.away if isinstance(getattr(e, "away", None), dict) else {}
            if e.away_busy:
                pass
            elif not aw.get("installed"):
                self.spawn(e.away_setup())
                e.set_status("Setting up Tailscale (a minute or two)")
            elif aw.get("state") == "Running":
                self.spawn(e.away_cmd("down"))
            elif aw.get("auth_url"):
                self.qrov = {"title": "Sign in to Tailscale", "url": aw["auth_url"]}
            else:
                self.spawn(e.away_cmd("up"))
                e.set_status("Turning Tailscale on")
        elif k == "bridge":
            on = e.bridge_on()
            core.save_override({"bridge": "off" if on else "on"})
            e.set_status("Companion bridge " + ("off" if on else "on: MeshHop chat pauses while other apps use the radio"))
        elif k == "mapclose":
            self.minfo = None
        elif k == "qrnode2":
            ct = e.nodedb.get(a[1])
            if ct:
                self.qrov = {"title": "Contact: " + clean(ct.get("adv_name") or a[1][:8]), "url": core.contact_url(ct)}
        elif k == "qrclose":
            self.qrov = None
        elif k == "qrme":
            info = (getattr(e.mc, "self_info", None) or {}) if e.mc else {}
            if info.get("public_key"):
                self.qrov = {"title": "My contact: " + clean(e.node_name or "?"), "url": core.my_contact_url(info)}
            else:
                e.set_status("Radio not connected: no card to show")
        elif k == "qrnode":
            ct = e.nodedb.get(self.nsel_pk) if self.nsel_pk else None
            if ct:
                self.qrov = {"title": "Contact: " + clean(ct.get("adv_name") or ct["public_key"][:8]), "url": core.contact_url(ct)}
            else:
                e.set_status("Pick a node first")
        elif k == "rsopen":
            self.rs_open()
        elif k == "rsclose":
            self.rset = None
        elif k == "rsname" and self.rset:
            self.rset["focus"] = True
        elif k == "rsstep" and self.rset:
            self.rset["focus"] = False
            self.rs_step(a[1], a[2])
        elif k == "rspreset" and self.rset:
            u = core.RADIO_PRESETS["usa"]
            self.rset["new"].update(freq=u[0], bw=u[1], sf=u[2], cr=u[3])
        elif k == "rsapply" and self.rset:
            self.rset["focus"] = False
            self.rset["new"]["name"] = (self.rset["new"]["name"] or "").strip()
            if not self.rset["new"]["name"]:
                e.set_status("The node name can't be empty")
            elif self.rs_changes():
                self.rset["confirm"] = True
        elif k == "rsback" and self.rset:
            self.rset["confirm"] = False
        elif k == "rsyes" and self.rset:
            new = dict(self.rset["cur"])
            new.update({kk: self.rset["new"][kk] for kk, _ in self.RS_FIELDS})
            dlog("lite: radio settings apply %s" % ["%s %r->%r" % (kk, o, nn) for kk, _, o, nn in self.rs_changes()])
            self.rset = None
            self.spawn(e.apply_settings(new))
        elif k == "advert":
            self.spawn(e.advert())
        elif k == "advert0":
            self.spawn(e.advert(flood=False))
        elif k == "upcheck":
            self.spawn(e.command("/update"))
        elif k == "upinstall":
            self.spawn(e.install_update("install"))
        elif k == "dash":
            self.spawn(e.command("/ui dashboard"))
        elif k == "quitl":
            self.spawn(e.command("/quit"))
        elif k == "mapsopen":
            self.mapsw = {"region": 0 if self.view_bbox else 1, "detail": 1, "msg": ""}
        elif k == "mapsclose":
            self.mapsw = None
        elif k == "mapsel" and self.mapsw:
            if a[1] == "region":
                n = len(mapdata.REGIONS) + 1
                self.mapsw["region"] = (self.mapsw["region"] + a[2]) % n
                if self.mapsw["region"] == 0 and not self.view_bbox:
                    self.mapsw["region"] = (1 if a[2] > 0 else n - 1)
            else:
                self.mapsw["detail"] = (self.mapsw["detail"] + a[2]) % len(mapdata.DETAILS)
            self.mapsw["msg"] = ""
        elif k == "map_dl" and self.mapsw:
            name, bbox = self.map_choice()
            self.mapsw["msg"] = self.dls.add(name, bbox, mapdata.DETAILS[self.mapsw["detail"]][0])
            dlog("lite maps: %s" % self.mapsw["msg"])
        elif k == "map_pause":
            self.dls.pause(a[1])
        elif k == "map_resume":
            self.dls.resume(a[1])
        elif k == "map_del":
            if self.del_arm[0] == a[1] and time.time() - self.del_arm[1] < 4:       # second click within 4 s confirms
                self.dls.delete(a[1])
                self.mfiles_t = 0
                self.tiles.clear()
                self.tlabels.clear()
                self.tpend.clear()
                self.del_arm = (None, 0.0)
            else:
                self.del_arm = (a[1], time.time())
                e.set_status("Click Delete again to remove this map")
        elif k == "reboot":
            if time.time() - self.hit_t < 4:             # second click within 4 s confirms
                e.power("reboot")
            else:
                e.set_status("Click Reboot Pi again to confirm")
            self.hit_t = time.time()
        self.dirty = True

    def open_dm(self, pk):
        e = self.e
        key = "dm:" + pk[:12]
        conv = e.convs.get(key)
        if conv is None:
            rec = e.nodedb.get(pk) or {}
            conv = core.Conv(key, clean(rec.get("adv_name") or pk[:8]), "dm", contact=rec)
            e.convs[key] = conv
            e.reorder()
        e.sel = e.order.index(conv) if conv in e.order else 0
        self.tab = T_CHAT
        self.mscroll = 0
        self.focus = None

    def submit(self):
        e = self.e
        text = e.buf.strip()
        e.buf = ""
        if text.startswith("/") and not text.startswith("//"):
            self.spawn(e.command(text))
        elif text and e.current:
            self.spawn(e.send(e.current, text[1:] if text.startswith("//") else text))
        self.mscroll = 0

    def handle(self, ev):
        e = self.e
        if ev.type in (pygame.MOUSEMOTION, pygame.MOUSEBUTTONDOWN, pygame.MOUSEBUTTONUP) and hasattr(ev, "pos"):
            self.ev_pos = ev.pos
        if self.keylog and ev.type in (pygame.KEYDOWN, pygame.KEYUP, pygame.TEXTINPUT):
            dlog("lite key: %s %s budget=%d down=%s" % (pygame.event.event_name(ev.type), pygame.key.name(ev.key) if ev.type != pygame.TEXTINPUT else repr(ev.text), self.text_budget, sorted(pygame.key.name(k) for k in self.down)))
        if ev.type == pygame.QUIT:
            self.running = False
        elif ev.type == pygame.MOUSEMOTION and not self.drag:
            self.last_move = time.monotonic()
            if self.warp_to is not None and tuple(ev.pos) == self.warp_to:
                self.warp_to = None                       # our own speed-up jump, not a real movement
                return
            pos = ev.pos
            if self.pspeed != 1.0 and ev.rel != (0, 0):
                nx = max(0, min(W - 1, int(pos[0] + ev.rel[0] * (self.pspeed - 1))))
                ny = max(0, min(H - 1, int(pos[1] + ev.rel[1] * (self.pspeed - 1))))
                if (nx, ny) != tuple(pos):
                    self.warp_to = (nx, ny)
                    pygame.mouse.set_pos((nx, ny))
                    pos = (nx, ny)
            ent = self.button_at(pos)
            old = self.hover
            if (ent[0] if ent else None) != (old[0] if old else None):
                if old is not None and old in self.bdraw:      # a button from a closed sheet must not be painted back
                    self.repaint(old, 0)
                self.hover = ent
                if ent is not None:
                    self.repaint(ent, 1)
        elif ev.type == pygame.MOUSEBUTTONDOWN and ev.button == 1:
            ent = self.button_at(ev.pos)
            if ent is not None:
                self.pressed = ent
                self.repaint(ent, 2)                      # shows instantly; the full redraw follows
            for r, a in reversed(self.buttons):
                if r.collidepoint(ev.pos):
                    if a[0] == "mapdrag":
                        self.drag = ev.pos
                        self.press_pos = ev.pos
                    else:
                        self.act(a)
                    break
        elif ev.type == pygame.MOUSEBUTTONUP:
            if self.drag and self.press_pos and self.tab == T_MAP and abs(ev.pos[0] - self.press_pos[0]) + abs(ev.pos[1] - self.press_pos[1]) < 6:
                best = min(((abs(x - ev.pos[0]) + abs(y - ev.pos[1]), pk) for x, y, pk in self.mdots), default=None)
                if best and best[0] <= 22:                  # a click on (or near) a dot opens its info; elsewhere closes it
                    self.minfo = best[1]
                    dlog("lite map: node info %s" % best[1][:8])
                else:
                    self.minfo = None
                self.dirty = True
            self.press_pos = None
            self.drag = None
            self.pressed = None
        elif ev.type == pygame.MOUSEMOTION and self.drag and self.mview:
            dx, dy = ev.pos[0] - self.drag[0], ev.pos[1] - self.drag[1]
            self.drag = ev.pos
            lat, lon, z = self.mview
            cx, cy = self.mxy(lat, lon, z)
            self.mview[0], self.mview[1] = self.mll(cx - dx, cy - dy, z)
            self.dirty = True
        elif ev.type == pygame.MOUSEWHEEL:
            if self.tab in (T_CHAT, T_CHAN):
                kd = "ch" if self.tab == T_CHAN else "dm"
                if getattr(self, "ev_pos", None) and self.ev_pos[0] < 4 + 100 + 300 or (not getattr(self, "ev_pos", None) and pygame.mouse.get_pos()[0] < 4 + 100 + 300):       # over the list of chats
                    self.lscroll[kd] = max(0, self.lscroll[kd] - ev.y * 3)
                else:
                    self.mscroll = max(0, self.mscroll + ev.y * 3)
            elif self.tab == T_NODES:
                self.nscroll = max(0, self.nscroll - ev.y * 3)
            elif self.tab == T_MAP and self.mview:
                self.mview[2] += 1 if ev.y > 0 else -1
            self.dirty = True
        elif ev.type == pygame.TEXTINPUT:
            now = time.monotonic()
            typing = self.tab in (T_CHAT, T_CHAN) or self.modal or (self.focus and self.tab == T_NODES) or (self.rset and self.rset["focus"])
            if typing and self.text_budget > 0 and not (ev.text == self.last_txt[0] and now - self.last_txt[1] < 0.03):
                self.text_budget -= 1
                self.last_txt = (ev.text, now)
                if self.rset:
                    if self.rset["focus"]:
                        self.rset["new"]["name"] = ((self.rset["new"]["name"] or "") + ev.text)[:31]
                elif self.modal:
                    self.modal["text"] = (self.modal["text"] + ev.text)[:2000]
                elif self.focus:
                    self.search[self.focus] = (self.search[self.focus] + ev.text)[:40]
                    self.search_changed()
                else:
                    e.buf += ev.text
            elif typing:
                self.dropped += 1
            self.dirty = True
        elif ev.type == pygame.KEYUP:
            self.down.discard(ev.key)
            if self.held and self.held[0] == ev.key:
                self.held = None
        elif ev.type == pygame.KEYDOWN:
            k = ev.key
            if k not in (pygame.K_LSHIFT, pygame.K_RSHIFT, pygame.K_LCTRL, pygame.K_RCTRL, pygame.K_LALT, pygame.K_RALT,
                         pygame.K_CAPSLOCK, pygame.K_LMETA, pygame.K_RMETA) and not getattr(ev, "synthetic", False):
                if k in self.down:
                    self.dropped += 1                      # the keyboard's auto-repeat, or a duplicate event
                    if self.dropped <= 5 or self.dropped % 50 == 0:
                        dlog("lite: ignored repeated key %s (%d so far)" % (pygame.key.name(k), self.dropped))
                else:
                    self.text_budget = 1
                    self.down.add(k)
            if k in (pygame.K_BACKSPACE, pygame.K_UP, pygame.K_DOWN, pygame.K_PAGEUP, pygame.K_PAGEDOWN):
                if not getattr(ev, "synthetic", False):
                    self.held = (k, time.monotonic() + 0.45)
            else:
                self.held = None
            if k == pygame.K_F12:                      # save a screenshot (also while a dialog is open)
                try:
                    d = os.path.join(core.DATA_DIR, "screenshots")
                    os.makedirs(d, exist_ok=True)
                    p = os.path.join(d, time.strftime("meshlite-%Y%m%d-%H%M%S.png"))
                    pygame.image.save(self.scr, p)
                    e.set_status("Screenshot saved: " + p)
                except Exception as ex:
                    e.set_status("Screenshot failed: %s" % ex)
            elif self.qrov and k == pygame.K_ESCAPE:
                self.qrov = None
            elif self.mapsw and k == pygame.K_ESCAPE:
                self.mapsw = None
            elif self.rset:
                rs = self.rset
                if k == pygame.K_ESCAPE:
                    if rs["confirm"]:
                        rs["confirm"] = False
                    else:
                        self.rset = None
                elif rs["focus"] and k == pygame.K_BACKSPACE:
                    rs["new"]["name"] = (rs["new"]["name"] or "")[:-1]
                elif rs["focus"] and k in (pygame.K_RETURN, pygame.K_KP_ENTER):
                    rs["focus"] = False
            elif self.modal:
                if k in (pygame.K_RETURN, pygame.K_KP_ENTER):
                    if ev.mod & pygame.KMOD_CTRL:
                        self.modal_send()
                    else:
                        self.modal["text"] = (self.modal["text"] + "\n")[:2000]
                elif k == pygame.K_BACKSPACE:
                    self.modal["text"] = self.modal["text"][:-1]
                elif k == pygame.K_ESCAPE:
                    self.modal = None
            elif self.focus and k in (pygame.K_RETURN, pygame.K_KP_ENTER):
                self.focus = None
            elif self.focus and k == pygame.K_BACKSPACE:
                self.search[self.focus] = self.search[self.focus][:-1]
                self.search_changed()
            elif self.focus and k == pygame.K_ESCAPE:
                if self.search[self.focus]:
                    self.search[self.focus] = ""
                    self.search_changed()
                else:
                    self.focus = None
            elif k in (pygame.K_RETURN, pygame.K_KP_ENTER):
                self.submit()
            elif k == pygame.K_BACKSPACE:
                e.buf = e.buf[:-1]
            elif k == pygame.K_PAGEUP:
                self.mscroll += 8 if self.tab in (T_CHAT, T_CHAN) else 0
                self.nscroll = max(0, self.nscroll - 12)
            elif k == pygame.K_PAGEDOWN:
                self.mscroll = max(0, self.mscroll - 8)
                self.nscroll += 12
            elif k in (pygame.K_UP, pygame.K_DOWN) and self.tab in (T_CHAT, T_CHAN) and e.order:
                kd = "ch" if self.tab == T_CHAN else "dm"
                vis = [i for i, c in enumerate(e.order) if (c.kind == "ch") == (kd == "ch") and (not self.search[kd] or self.search[kd].lower() in c.label.lower())]
                if vis:
                    pos = vis.index(e.sel) if e.sel in vis else (0 if k == pygame.K_DOWN else len(vis) - 1)
                    e.sel = vis[max(0, min(len(vis) - 1, pos + (1 if k == pygame.K_DOWN else -1)))]
                    self.sugsel = None
                    self.lkeep = True
                self.mscroll = 0
            elif k == pygame.K_TAB:
                self.tab = (self.tab + 1) % len(TABS)
            elif k == pygame.K_ESCAPE:
                e.buf = ""
            elif pygame.K_F1 <= k <= pygame.K_F7:
                self.act(("tab", k - pygame.K_F1))
            self.dirty = True

    def search_changed(self):
        self.lscroll = {"dm": 0, "ch": 0}
        self.nscroll = 0
        self.nsel = 0
        self.dirty = True

    def key_tick(self):
        """Hold-to-repeat for Backspace / arrows only, and never straight after a slow frame."""
        now = time.monotonic()
        stalled = now - self.loop_t > 0.15
        self.loop_t = now
        if self.down:
            try:
                pr = pygame.key.get_pressed()
                self.down = {k for k in self.down if pr[k]}
            except (IndexError, pygame.error):
                self.down.clear()
        if not self.held:
            return
        k, t_next = self.held
        try:
            down = pygame.key.get_pressed()[k]
        except (IndexError, pygame.error):
            down = False
        if not down:
            self.held = None
        elif stalled:
            self.held = (k, now + 0.3)
        elif now >= t_next:
            self.held = (k, now + 0.05)
            self.handle(pygame.event.Event(pygame.KEYDOWN, key=k, mod=0, unicode="", scancode=0, synthetic=True))

    def run(self):
        """The screen: runs on the main thread; the radio engine runs on its own thread, so a busy radio
        can never freeze the pointer (Python switches threads every 2 ms)."""
        e = self.e
        sys.setswitchinterval(0.002)
        import signal
        for sg in (signal.SIGTERM, signal.SIGHUP):          # signals only reach the main thread: stop cleanly (atexit saves the nodes)
            signal.signal(sg, lambda *_: sys.exit(0))
        self.loop = asyncio.new_event_loop()

        def engine():
            asyncio.set_event_loop(self.loop)
            self.loop.create_task(e.radio_loop())
            self.loop.create_task(pi_loop())
            self.loop.run_forever()

        async def pi_loop():                       # the Pi's temperature / IP / uptime: slow to read on a Zero, so not on the screen thread
            while True:
                try:
                    await asyncio.get_running_loop().run_in_executor(None, e.refresh_pi)
                    self.cpu_tick()
                    self.dls.tick()
                    if self.mapsw:
                        self.dirty = True
                except Exception as ex:
                    dlog("lite: refresh_pi %r" % (ex,))
                await asyncio.sleep(2)
        threading.Thread(target=engine, daemon=True, name="engine").start()
        last = 0
        while self.running and not getattr(e, "quit_requested", False):
            self.pump_t_prev = self.pump_t
            self.pump("loop")
            for ev in pygame.event.get():
                self.handle(ev)
            self.key_tick()
            now = time.time()
            mn = time.strftime("%M")
            if self.red_mode() and now - getattr(self, "_bridge_t", 0) >= 0.1:     # keeps the red frame pulsing and its label moving
                self._bridge_t = now
                self.dirty = True
            if self.tab == 0 and mn != self.last_min:           # the clock tile
                self.dirty = True
            self.last_min = mn
            if e.dirty or self.dirty or now - last >= (0.5 if self.tab in (T_CHAT, T_CHAN) else 5.0 if self.tab == 0 else 2.0):
                e.dirty = self.dirty = False
                t0 = time.perf_counter()
                try:
                    self.draw()
                except RuntimeError as ex:                # the engine changed a list while we were reading it: try again
                    self.dirty = True
                    dlog("lite: redraw retry (%s)" % ex)
                dt = (time.perf_counter() - t0) * 1000
                self.pf[0] += 1
                self.pf[1] += dt
                self.pf[2] = max(self.pf[2], dt)
                last = now
                self.part = False
            elif self.part:
                self.part = False
                t0 = time.perf_counter()
                try:
                    self.draw_part()
                except Exception as ex:
                    dlog("lite: partial redraw %r" % (ex,))
                    self.dirty = True
                self.pf[4] += (time.perf_counter() - t0) * 1000
                self.pf[5] += 1
            if now - self.pf[3] >= 60:
                if self.pf[0] or self.pf[5]:
                    dlog("lite perf: %d draws in 60s, avg %.0f ms, max %.0f ms, %d partial (avg %.1f ms), longest gap between mouse checks %.0f ms (at %s), tab %s, tiles cached %d" % (
                        self.pf[0], self.pf[1] / max(1, self.pf[0]), self.pf[2], self.pf[5], self.pf[4] / max(1, self.pf[5]), self.gap_max, self.gap_at, TABS[self.tab], len(self.tiles)))
                self.pf = [0, 0.0, 0.0, now, 0.0, 0]
                self.gap_max = 0.0
            # pointer in use: look every 4 ms so the cursor follows the hand; idle: every 40 ms (light on a Zero)
            time.sleep(0.004 if time.monotonic() - self.last_move < 1.5 else 0.04)


def main():
    try:
        app = Lite()
        app.run()
        code = getattr(app.e, "quit_code", 0)
    except Exception:
        import traceback
        log("meshlite fatal:\n" + traceback.format_exc())
        raise
    sys.exit(code)


if __name__ == "__main__":
    main()

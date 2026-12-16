#!/usr/bin/env python3
"""MeshTerm screen sharing (VNC).

A small RFB 3.8 server so a Windows/Mac/Linux VNC viewer can see and control the MeshTerm screen.
MeshTerm draws straight to the display (no desktop session), so ordinary VNC servers cannot share it.

Layout, to keep the main screen loop cheap:
  * The server runs as its OWN process ("serve"), pinned to the least busy CPU core and niced, so the
    screen loop is not slowed down. It only exists while screen sharing is switched on.
  * The screen loop copies a frame into shared memory only while a viewer is connected (about 5 times a
    second); the server process finds the changed tiles and compresses them (ZRLE, or Raw for old viewers).
  * Mouse and keyboard from the viewer come back as text lines on the server's stdout and are turned into
    normal pygame events by VncHost.

Only LAN (private) addresses and Tailscale (100.64.0.0/10) are accepted. VNC passwords use the first 8
characters. Settings: vnc = on|off, vnc_password, vnc_port (5900).
"""
import asyncio
import ipaddress
import os
import secrets
import struct
import subprocess
import sys
import threading
import time
import zlib

MAGIC = 0x4D545653
HDR = 32                      # magic, width, height, seq, viewers (5 x u32) + padding
TILE = 64


def _rev8(b):
    return int("{:08b}".format(b)[::-1], 2)


def vnc_response(password, challenge):
    from Crypto.Cipher import DES
    key = bytes(_rev8(b) for b in (password.encode("latin-1", "replace")[:8].ljust(8, b"\0")))
    c = DES.new(key, DES.MODE_ECB)
    return c.encrypt(challenge[:8]) + c.encrypt(challenge[8:16])


def allowed_peer(ip):
    try:
        a = ipaddress.ip_address(ip.split("%")[0])
    except ValueError:
        return False
    if a.is_loopback or a.is_private or a.is_link_local:
        return True
    return a.version == 4 and a in ipaddress.ip_network("100.64.0.0/10")


# =====================================================================  server process
def pick_quiet_core():
    """The least busy core over half a second (the screen loop keeps its own core)."""
    def read():
        out = {}
        with open("/proc/stat") as f:
            for ln in f:
                if ln.startswith("cpu") and ln[3:4].isdigit():
                    p = ln.split()
                    v = [int(x) for x in p[1:9]]
                    out[int(p[0][3:])] = (sum(v), v[3] + v[4])
        return out
    a = read()
    time.sleep(0.5)
    b = read()
    best, best_use = None, 2.0
    for c in b:
        dt, di = b[c][0] - a.get(c, (0, 0))[0], b[c][1] - a.get(c, (0, 0))[1]
        use = (dt - di) / dt if dt > 0 else 1.0
        if use < best_use:
            best, best_use = c, use
    return best


def emit(line):
    try:
        os.write(1, (line + "\n").encode())
    except OSError:
        pass


class Server:
    def __init__(self, port, shm_name, w, h, password):
        from multiprocessing import shared_memory
        self.port, self.w, self.h, self.pw = port, w, h, password
        self.shm = shared_memory.SharedMemory(name=shm_name)
        self.stride = w * 4
        self.client = None
        self.fails = 0

    def header(self):
        return struct.unpack_from("<5I", self.shm.buf, 0)

    def set_viewers(self, n):
        struct.pack_into("<I", self.shm.buf, 16, n)

    async def handle(self, reader, writer):
        peer = writer.get_extra_info("peername")
        ip = peer[0] if peer else ""
        if not allowed_peer(ip):
            emit("LOG refused %s (not a LAN address)" % ip)
            writer.close()
            return
        if self.client is not None:                              # one viewer at a time: the new one wins
            try:
                self.client.close()
            except Exception:
                pass
        self.client = writer
        try:
            await self.session(reader, writer, ip)
        except (asyncio.IncompleteReadError, ConnectionError, OSError):
            pass
        except Exception as ex:
            emit("LOG session error %r" % (ex,))
        finally:
            if self.client is writer:
                self.client = None
                self.set_viewers(0)
                emit("LOG viewer %s left" % ip)
            try:
                writer.close()
            except Exception:
                pass

    async def session(self, reader, writer, ip):
        writer.write(b"RFB 003.008\n")
        ver = await asyncio.wait_for(reader.readexactly(12), 15)
        if not ver.startswith(b"RFB 003."):
            return
        writer.write(bytes([1, 2]))                              # one security type: VNC authentication
        await writer.drain()
        sec = (await asyncio.wait_for(reader.readexactly(1), 15))[0]
        if sec != 2:
            return
        ch = os.urandom(16)
        writer.write(ch)
        await writer.drain()
        resp = await asyncio.wait_for(reader.readexactly(16), 30)
        if resp != vnc_response(self.pw, ch):
            self.fails += 1
            emit("LOG wrong password from %s" % ip)
            await asyncio.sleep(min(10, 1 + self.fails))        # slow down guessing
            reason = b"Wrong password"
            writer.write(struct.pack(">I", 1) + struct.pack(">I", len(reason)) + reason)
            await writer.drain()
            return
        self.fails = 0
        writer.write(struct.pack(">I", 0))
        await reader.readexactly(1)                              # ClientInit (shared flag)
        name = b"MeshTerm"
        writer.write(struct.pack(">HH", self.w, self.h) +
                     struct.pack(">BBBBHHHBBB3x", 32, 24, 0, 1, 255, 255, 255, 16, 8, 0) +
                     struct.pack(">I", len(name)) + name)
        await writer.drain()
        emit("LOG viewer %s connected" % ip)
        self.set_viewers(1)
        try:
            c = pick_quiet_core()
            if c is not None and hasattr(os, "sched_setaffinity"):
                os.sched_setaffinity(0, {c})
        except OSError:
            pass
        st = {"want": False, "full": True, "enc": [0], "prev": None, "seq": -1, "z": zlib.compressobj(1)}
        sender = asyncio.ensure_future(self.sender(writer, st))
        buttons = 0
        try:
            while True:
                t = (await reader.readexactly(1))[0]
                if t == 0:                                       # SetPixelFormat (we always send 32-bit true colour)
                    await reader.readexactly(19)
                elif t == 2:                                     # SetEncodings
                    _, n = struct.unpack(">BH", await reader.readexactly(3))
                    st["enc"] = list(struct.unpack(">%di" % n, await reader.readexactly(4 * n))) if n else [0]
                elif t == 3:                                     # FramebufferUpdateRequest
                    inc, x, y, w, h = struct.unpack(">BHHHH", await reader.readexactly(9))
                    st["want"] = True
                    if not inc:
                        st["full"] = True
                elif t == 4:                                     # KeyEvent
                    down, _, key = struct.unpack(">BHI", await reader.readexactly(7))
                    emit("K %d %d" % (down, key))
                elif t == 5:                                     # PointerEvent
                    mask, x, y = struct.unpack(">BHH", await reader.readexactly(5))
                    emit("P %d %d %d" % (x, y, mask))
                elif t == 6:                                     # ClientCutText
                    _, n = struct.unpack(">3xI", await reader.readexactly(7))
                    await reader.readexactly(min(n, 1 << 20))
                else:
                    return
        finally:
            sender.cancel()

    async def sender(self, writer, st):
        n = self.stride * self.h
        while True:
            await asyncio.sleep(0.1)
            if not st["want"]:
                continue
            magic, w, h, seq, _v = self.header()
            if magic != MAGIC:
                continue
            if seq == st["seq"] and not st["full"]:
                continue
            snap = bytes(self.shm.buf[HDR:HDR + n])
            rects = self.diff(st, snap)
            st["seq"] = seq
            if not rects:
                if st["full"]:
                    st["full"] = False
                continue
            use_zrle = 16 in st["enc"]
            body = []
            for (x, y, rw, rh, band) in rects:
                if use_zrle:
                    data = self.zrle(st, band, x, rw, rh)
                    body.append(struct.pack(">HHHHiI", x, y, rw, rh, 16, len(data)) + data)
                else:
                    rows = b"".join(band[r * self.stride + x * 4:r * self.stride + (x + rw) * 4] for r in range(rh))
                    body.append(struct.pack(">HHHHi", x, y, rw, rh, 0) + rows)
            writer.write(struct.pack(">BxH", 0, len(body)) + b"".join(body))
            await writer.drain()
            st["want"] = False
            st["full"] = False
            st["prev"] = snap

    def diff(self, st, snap):
        """One rectangle per 64-row band that changed: (x, y, w, h, bytes of that band)."""
        prev, S, T = st["prev"], self.stride, TILE
        rects = []
        for y0 in range(0, self.h, T):
            bh = min(T, self.h - y0)
            a, b = y0 * S, (y0 + bh) * S
            band = snap[a:b]
            if prev is not None and not st["full"]:
                pb = prev[a:b]
                if pb == band:
                    continue
                lo, hi = None, None
                for tx in range(0, self.w, T):
                    tw = min(T, self.w - tx)
                    for r in range(bh):
                        o = r * S + tx * 4
                        if pb[o:o + tw * 4] != band[o:o + tw * 4]:
                            if lo is None:
                                lo = tx
                            hi = tx + tw
                            break
                if lo is None:
                    continue
                rects.append((lo, y0, hi - lo, bh, band))
            else:
                rects.append((0, y0, self.w, bh, band))
        return rects

    def zrle(self, st, band, x, rw, rh):
        """ZRLE: raw-pixel tiles (CPIXEL = 3 bytes) in one persistent zlib stream per viewer."""
        S = self.stride
        rgb = bytearray(rw * rh * 3)                              # whole band converted BGRA -> BGR with 3 slice copies
        sub = bytearray(rw * rh * 4)
        for r in range(rh):
            sub[r * rw * 4:(r + 1) * rw * 4] = band[r * S + x * 4:r * S + (x + rw) * 4]
        rgb[0::3] = sub[0::4]
        rgb[1::3] = sub[1::4]
        rgb[2::3] = sub[2::4]
        out = bytearray()
        for tx in range(0, rw, TILE):
            tw = min(TILE, rw - tx)
            out.append(0)                                        # subencoding 0: raw tile
            for r in range(rh):
                o = (r * rw + tx) * 3
                out += rgb[o:o + tw * 3]
        z = st["z"]
        return z.compress(bytes(out)) + z.flush(zlib.Z_SYNC_FLUSH)

    async def run(self):
        srv = await asyncio.start_server(self.handle, "0.0.0.0", self.port)
        emit("LOG listening on port %d" % self.port)
        async with srv:
            await srv.serve_forever()


def serve(argv):
    port, name, w, h = int(argv[0]), argv[1], int(argv[2]), int(argv[3])
    try:
        os.nice(10)
        c = pick_quiet_core()
        if c is not None and hasattr(os, "sched_setaffinity"):
            os.sched_setaffinity(0, {c})
    except OSError:
        pass
    pw = os.environ.get("VNC_PASSWORD", "")
    s = Server(port, name, w, h, pw)
    asyncio.run(s.run())


# =====================================================================  main-process side
KEYSYMS = {0xff08: "BACKSPACE", 0xff09: "TAB", 0xff0d: "RETURN", 0xff8d: "KP_ENTER", 0xff1b: "ESCAPE",
           0xff51: "LEFT", 0xff52: "UP", 0xff53: "RIGHT", 0xff54: "DOWN", 0xff55: "PAGEUP", 0xff56: "PAGEDOWN",
           0xff50: "HOME", 0xff57: "END", 0xffff: "DELETE", 0xff63: "INSERT", 0xffe1: "LSHIFT", 0xffe2: "RSHIFT",
           0xffe3: "LCTRL", 0xffe4: "RCTRL", 0xffe9: "LALT", 0xffea: "RALT", 0xffe5: "CAPSLOCK"}
for _i in range(1, 13):
    KEYSYMS[0xffbd + _i] = "F%d" % _i


class VncHost:
    """Starts/stops the server process (settings vnc = on|off) and bridges frames and input."""

    def __init__(self, core, pygame, dlog, size):
        self.core, self.pg, self.dlog = core, pygame, dlog
        self.w, self.h = size
        self.proc = None
        self.shm = None
        self.check_t = 0.0
        self.push_t = 0.0
        self.respawn_t = 0.0
        self.buttons = 0
        self.pos = (0, 0)
        self.mods = 0

    # ---- settings
    def wanted(self):
        return str(self.core.CFG.get("vnc", "off")).strip().lower() in ("on", "yes", "true", "1")

    def password(self):
        pw = str(self.core.CFG.get("vnc_password", "")).strip()
        if not pw:
            pw = secrets.token_urlsafe(8).replace("-", "x").replace("_", "y")[:8]
            self.core.save_override({"vnc_password": pw})
        return pw[:8]

    def port(self):
        try:
            return int(self.core.CFG.get("vnc_port", 5900))
        except (TypeError, ValueError):
            return 5900

    # ---- the screen loop calls this every iteration: cheap when off or nobody is watching
    def tick(self, surf):
        now = time.monotonic()
        if now - self.check_t > 3.0:
            self.check_t = now
            self.manage()
        if self.shm is None or self.proc is None:
            return
        if now - self.push_t < 0.2:
            return
        try:
            magic, w, h, seq, viewers = struct.unpack_from("<5I", self.shm.buf, 0)
            if viewers < 1:
                return
            self.push_t = now
            if surf.get_size() != (self.w, self.h):
                return
            data = self.pg.image.tobytes(surf, "BGRA")
            self.shm.buf[HDR:HDR + len(data)] = data
            struct.pack_into("<I", self.shm.buf, 12, (seq + 1) & 0xffffffff)
        except Exception as ex:
            self.dlog("vnc: frame push failed %r" % (ex,))

    def manage(self):
        alive = self.proc is not None and self.proc.poll() is None
        if self.wanted():
            if not alive and time.monotonic() - self.respawn_t > 10:
                self.respawn_t = time.monotonic()
                self.start()
        elif self.proc is not None:
            self.stop()

    def start(self):
        from multiprocessing import shared_memory
        self.stop()
        try:
            name = "meshterm-vnc-%d" % os.getpid()
            try:
                shared_memory.SharedMemory(name=name).unlink()   # a leftover from a crash
            except FileNotFoundError:
                pass
            self.shm = shared_memory.SharedMemory(name=name, create=True, size=HDR + self.w * self.h * 4)
            struct.pack_into("<5I", self.shm.buf, 0, MAGIC, self.w, self.h, 0, 0)
            env = dict(os.environ, VNC_PASSWORD=self.password())
            self.proc = subprocess.Popen([sys.executable, "-u", os.path.abspath(__file__), "serve", str(self.port()), name,
                                          str(self.w), str(self.h)], env=env, stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL, text=True)
            threading.Thread(target=self.reader, args=(self.proc,), daemon=True, name="vnc-in").start()
            self.dlog("vnc: screen sharing on, port %d (%dx%d)" % (self.port(), self.w, self.h))
        except Exception as ex:
            self.dlog("vnc: could not start %r" % (ex,))
            self.stop()

    def stop(self):
        p, self.proc = self.proc, None
        if p is not None:
            try:
                p.terminate()
                p.wait(timeout=3)
            except Exception:
                try:
                    p.kill()
                except Exception:
                    pass
            self.dlog("vnc: screen sharing off")
        if self.shm is not None:
            try:
                self.shm.close()
                self.shm.unlink()
            except Exception:
                pass
            self.shm = None

    # ---- input from the viewer
    def reader(self, proc):
        for ln in proc.stdout:
            try:
                p = ln.split()
                if not p:
                    continue
                if p[0] == "P":
                    self.pointer(int(p[1]), int(p[2]), int(p[3]))
                elif p[0] == "K":
                    self.key(int(p[1]), int(p[2]))
                elif p[0] == "LOG":
                    self.dlog("vnc: " + ln[4:].strip())
            except Exception as ex:
                self.dlog("vnc: bad input %r" % (ex,))

    def pointer(self, x, y, mask):
        pg = self.pg
        post = pg.event.post
        pos = (max(0, min(self.w - 1, x)), max(0, min(self.h - 1, y)))
        if pos != self.pos:
            post(pg.event.Event(pg.MOUSEMOTION, pos=pos, rel=(0, 0), buttons=(mask & 1, (mask >> 1) & 1, (mask >> 2) & 1)))
            self.pos = pos
        for bit, btn in ((0, 1), (1, 2), (2, 3)):
            was, now = (self.buttons >> bit) & 1, (mask >> bit) & 1
            if now != was:
                post(pg.event.Event(pg.MOUSEBUTTONDOWN if now else pg.MOUSEBUTTONUP, pos=pos, button=btn))
        if mask & 8 and not self.buttons & 8:
            post(pg.event.Event(pg.MOUSEWHEEL, x=0, y=1, flipped=False))
        if mask & 16 and not self.buttons & 16:
            post(pg.event.Event(pg.MOUSEWHEEL, x=0, y=-1, flipped=False))
        self.buttons = mask

    def key(self, down, sym):
        pg = self.pg
        text = ""
        name = KEYSYMS.get(sym)
        if name:
            k = getattr(pg, "K_" + name, 0)
        elif 0x20 <= sym <= 0x7e:
            k = ord(chr(sym).lower())
            text = chr(sym)
        elif 0xa0 <= sym <= 0xff:
            k, text = sym, chr(sym)
        else:
            return
        if name in ("LSHIFT", "RSHIFT"):
            self.mods = (self.mods | pg.KMOD_SHIFT) if down else (self.mods & ~pg.KMOD_SHIFT)
        elif name in ("LCTRL", "RCTRL"):
            self.mods = (self.mods | pg.KMOD_CTRL) if down else (self.mods & ~pg.KMOD_CTRL)
        post = pg.event.post
        if down:
            post(pg.event.Event(pg.KEYDOWN, key=k, mod=self.mods, unicode=text, scancode=0))
            if text and not (self.mods & pg.KMOD_CTRL):
                post(pg.event.Event(pg.TEXTINPUT, text=text))
        else:
            post(pg.event.Event(pg.KEYUP, key=k, mod=self.mods, unicode=text, scancode=0))


if __name__ == "__main__":
    if len(sys.argv) >= 6 and sys.argv[1] == "serve":
        serve(sys.argv[2:])
    else:
        print("usage: vncsrv.py serve PORT SHMNAME WIDTH HEIGHT   (started by MeshTerm; password in env VNC_PASSWORD)")

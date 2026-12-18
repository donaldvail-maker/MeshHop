"""MeshHop remote app API: a small WebSocket endpoint (no web pages) so the MeshHop phone app can chat through a Pi
from anywhere. MeshHop keeps the radio the whole time, so the Pi keeps recording messages, nodes and stats.

Listens on remote_port (default 8765). Reach it on the home network (ws://<pi-ip>:8765/ws) or through Tailscale Funnel
(wss://<name>.ts.net/ws, no app needed on the phone). Every connection must log in with a device token first.
Protocol (JSON text frames, one object each; "id" in a request is echoed as "re" in its reply): see docs/REMOTE-API.md
"""
import asyncio
import base64
import hashlib
import hmac
import json
import os
import secrets
import time

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
PROTO = 1
READ_OPS = {"state", "msgs", "nodes", "node", "info", "packets", "ping", "bye"}     # all a read-only pairing may use
MAX_FRAME = 1 << 20
CODE_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"      # no 0/O/1/I


class Closed(Exception):
    pass


class RemoteAPI:
    def __init__(self, app, core):
        import webui
        self.app, self.core = app, core
        self.web = webui.WebUI(app, core)             # reused only for its data helpers (state, msgs, nodes, send); never started
        self.server, self.port, self.error = None, None, ""
        self.tpath = os.path.join(core.DATA_DIR, "remote-tokens.json")
        self.tokens = self._load()                    # sha256(token) -> {"name", "created", "last"}
        self.codes = {}                               # pairing code -> expiry
        self.fails = []                               # times of recent failed logins (any client)
        self.conns = set()
        self.active = {}                              # logged-in connections -> the app's name (the Pi screen shows a banner)

    # ---------------- settings
    def wanted(self):
        cfg = self.core.CFG
        on = str(cfg.get("remote_api", "off")).strip().lower() in ("on", "yes", "true", "1")
        try:
            port = int(cfg.get("remote_port", "8765") or 8765)
        except ValueError:
            port = 8765
        return on and not self.core.offline_mode(), port

    async def loop(self):
        while True:
            want, port = self.wanted()
            if self.server and (not want or port != self.port):
                self.server.close()
                for ws in list(self.conns):
                    ws.close()
                self.server = None
                self.core.log("remote app API stopped")
            if want and not self.server:
                try:
                    self.server = await asyncio.start_server(self.handle, host="0.0.0.0", port=port, reuse_address=True)
                    self.port, self.error = port, ""
                    self.core.log(f"remote app API on port {port}")
                except OSError as e:
                    if self.error != str(e):
                        self.core.log(f"remote app API could not start on port {port}: {e}")
                    self.error = f"Port {port} is not available ({e.strerror or e})"
            await asyncio.sleep(2)

    # ---------------- tokens and pairing
    def _load(self):
        try:
            with open(self.tpath) as f:
                d = json.load(f)
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save(self):
        tmp = self.tpath + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.tokens, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.tpath)

    @staticmethod
    def _h(token):
        return hashlib.sha256(token.encode()).hexdigest()

    def new_pair_code(self, scope="full"):
        """One-time code (valid 10 minutes) to show on the Pi as a QR code; the phone swaps it for its own long token.
        scope "read" makes a read-only pairing: the token can look but not send, mark read, open chats or change anything."""
        now = time.time()
        self.codes = {c: v for c, v in self.codes.items() if v[0] > now}
        code = "".join(secrets.choice(CODE_CHARS) for _ in range(10))
        self.codes[code] = (now + 600, "read" if scope == "read" else "full")
        self.core.dlog(f"remote: pairing code made ({'read-only, ' if scope == 'read' else ''}10 min, one use)")
        return code

    def paired(self):
        return [{"name": v.get("name", "?"), "created": v.get("created", 0), "last": v.get("last", 0), "id": k[:8],
                 "scope": v.get("scope", "full")}
                for k, v in self.tokens.items()]

    def forget_all(self):
        self.tokens = {}
        self._save()
        for ws in list(self.conns):
            ws.close()
        self.core.dlog("remote: all paired apps forgotten")

    def _locked(self):
        now = time.time()
        self.fails = [t for t in self.fails if now - t < 60]
        return len(self.fails) >= 5

    # ---------------- HTTP upgrade and WebSocket framing
    async def handle(self, reader, writer):
        ws = None
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            lines = head.decode("latin-1").split("\r\n")
            parts = lines[0].split(" ")
            hdr = {}
            for ln in lines[1:]:
                if ":" in ln:
                    k, v = ln.split(":", 1)
                    hdr[k.strip().lower()] = v.strip()
            path = parts[1].split("?")[0] if len(parts) > 1 else ""
            if path != "/ws" or "websocket" not in hdr.get("upgrade", "").lower() or not hdr.get("sec-websocket-key"):
                writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
                return
            acc = base64.b64encode(hashlib.sha1((hdr["sec-websocket-key"] + GUID).encode()).digest()).decode()
            writer.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                          f"Sec-WebSocket-Accept: {acc}\r\n\r\n").encode())
            await writer.drain()
            ws = Conn(reader, writer)
            self.conns.add(ws)
            await self.session(ws)
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError, Closed, OSError):
            pass
        except Exception as e:
            self.core.dlog(f"remote: connection error {e!r}")
        finally:
            if ws:
                self.conns.discard(ws)
            try:
                writer.close()
            except Exception:
                pass

    # ---------------- one connection
    async def session(self, ws):
        authed = False
        scope = "full"
        pusher = None
        try:
            while True:
                msg = await asyncio.wait_for(ws.recv(), 60 if authed else 15)
                if msg is None:
                    return
                try:
                    req = json.loads(msg)
                    op = str(req.get("op", ""))
                except (ValueError, AttributeError):
                    await ws.send_json({"op": "error", "error": "bad json"})
                    continue
                rid = req.get("id")
                if not authed:
                    if op not in ("hello", "pair"):
                        await ws.send_json({"op": "error", "error": "log in first", "re": rid})
                        return
                    if self._locked():
                        await ws.send_json({"op": "error", "error": "too many tries, wait a minute", "re": rid})
                        return
                    if op == "pair":
                        code = str(req.get("code", "")).strip().upper()
                        exp, cscope = self.codes.pop(code, (0, "full")) if code else (0, "full")
                        if exp < time.time():
                            self.fails.append(time.time())
                            await ws.send_json({"op": "error", "error": "bad or expired pairing code", "re": rid})
                            return
                        token = secrets.token_urlsafe(32)
                        self.tokens[self._h(token)] = {"name": str(req.get("name") or "phone")[:40], "created": time.time(),
                                                       "last": time.time(), "scope": cscope}
                        self._save()
                        self.core.dlog("remote: app paired: " + str(req.get("name"))[:40])
                        await ws.send_json({"op": "paired", "token": token, "scope": cscope, "re": rid})
                        return
                    h = self._h(str(req.get("token", "")))
                    rec = next((v for k, v in self.tokens.items() if hmac.compare_digest(k, h)), None)
                    if not rec:
                        self.fails.append(time.time())
                        await ws.send_json({"op": "error", "error": "not paired", "re": rid})
                        return
                    rec["last"] = time.time()
                    authed = True
                    scope = rec.get("scope", "full")
                    self.active[ws] = rec.get("name", "phone")
                    self.app.dirty = True
                    a = self.app
                    await ws.send_json({"op": "hello", "ok": True, "proto": PROTO, "version": self.core.installed_version(),
                                        "node": a.node_name, "connected": bool(a.connected), "max_len": self.core.MAX_LEN,
                                        "scope": scope, "re": rid})
                    self.core.dlog("remote: app logged in")
                    pusher = asyncio.create_task(self.pusher(ws))
                    continue
                if scope == "read" and op not in READ_OPS:
                    await ws.send_json({"op": op, "error": "read-only pairing: this action is not allowed", "code": "read_only",
                                        "re": rid})
                    continue
                try:
                    r = await self.do(op, req)
                except Exception as e:
                    self.core.dlog(f"remote: {op} failed {e!r}")
                    r = {"error": "failed"}
                if op == "bye":
                    return
                r = dict(r)
                r.setdefault("op", op)
                r["re"] = rid
                await ws.send_json(r)
        finally:
            if pusher:
                pusher.cancel()
            if self.active.pop(ws, None) is not None:
                self.app.dirty = True
            ws.close()

    async def do(self, op, req):
        w, a = self.web, self.app
        if op == "ping":
            return {"now": time.time()}
        if op == "bye":
            return {"ok": True}
        if op == "state":
            return w.state(lite=req.get("lite", True) not in (False, 0, "0", "false"))   # "lite":false adds the node list
        if op == "packets":
            def num(k):
                try:
                    return float(req[k]) if req.get(k) not in (None, "") else None
                except (TypeError, ValueError):
                    return None
            win = num("win")
            win = 600 if win is None else int(win)
            pk, more = a.packet_page(since=num("since"), before=num("before"), limit=min(500, int(num("limit") or 300)),
                                     kind=req.get("type") or None)
            return {"stats": a.packet_stats(win), "names": a.PKT_NAMES, "packets": pk, "more": more, "total": len(a.packets),
                    "oldest": a.packets[0]["ts"] if a.packets else None}
        if op == "msgs":
            return w.msgs(str(req.get("key", "")))
        if op == "nodes":
            return w.nodes()
        if op == "node":
            code, d = w.node(str(req.get("key", "")))
            return d if code == 200 else {"error": d.get("error", "failed")}
        if op == "info":
            return w.info()
        if op == "send":
            code, d = w.do_send(req)
            return d
        if op == "read":
            c = a.convs.get(str(req.get("key", "")))
            if c:
                c.unread = 0
                a.dirty = True
            return {"ok": True}
        if op == "dm":
            ct = w.find(str(req.get("key", "")))
            if not ct:
                return {"error": "Unknown node"}
            c = a.conv("dm:" + ct["public_key"][:12], a.cname(ct), "dm", contact=ct)
            a.reorder()
            a.dirty = True
            return {"key": c.key}
        return {"error": "unknown op"}

    # ---------------- live pushes
    async def pusher(self, ws):
        """Tells the app about new messages as they arrive, and when the radio or the conversation list changes."""
        a, w = self.app, self.web
        last = {}                                   # conversation key -> the newest message object already pushed
        for c in list(a.convs.values()):
            last[c.key] = c.msgs[-1] if c.msgs else None
        prev_status = None
        prev_convs = None
        n = 0
        while True:
            await asyncio.sleep(0.5)
            n += 1
            for c in list(a.convs.values()):
                if not c.msgs:
                    continue
                tail = c.msgs[-1]
                old = last.get(c.key)
                if tail is old:
                    continue
                new = []
                for m in reversed(list(c.msgs)):
                    if m is old:
                        break
                    new.append(m)
                last[c.key] = tail
                for m in reversed(new[:30]):
                    await ws.send_json({"op": "event", "type": "msg", "key": c.key, "label": c.label,
                                        "msg": {"ts": m["ts"], "who": a.who_label(m, c), "text": m["text"], "dir": m["dir"],
                                                "st": m.get("st", ""), "snr": m.get("snr"), "hops": m.get("hops"),
                                                "id": m.get("id")}})
            st = (bool(a.connected), a.status or "", a.node_name or "")
            if st != prev_status:
                prev_status = st
                await ws.send_json({"op": "event", "type": "status", "connected": st[0], "status": st[1], "node": st[2]})
            cv = tuple(c.key for c in a.order)
            if cv != prev_convs:
                prev_convs = cv
                await ws.send_json({"op": "event", "type": "convs"})
            if n % 50 == 0:
                await ws.ping()


class Conn:
    def __init__(self, reader, writer):
        self.r, self.w = reader, writer
        self.lock = asyncio.Lock()
        self.dead = False

    def close(self):
        self.dead = True
        try:
            self.w.close()
        except Exception:
            pass

    async def _frame(self, op, data):
        n = len(data)
        head = bytes([0x80 | op])
        head += bytes([n]) if n < 126 else (b"\x7e" + n.to_bytes(2, "big")) if n < 65536 else (b"\x7f" + n.to_bytes(8, "big"))
        async with self.lock:
            if self.dead:
                raise Closed()
            self.w.write(head + data)
            await asyncio.wait_for(self.w.drain(), 15)

    async def send_json(self, obj):
        await self._frame(1, json.dumps(obj, separators=(",", ":")).encode())

    async def ping(self):
        await self._frame(9, b"")

    async def recv(self):
        """Next text message, or None when the app closed. Handles pings, pongs and fragmented messages."""
        buf, first = b"", None
        while True:
            b1, b2 = await self.r.readexactly(2)
            fin, op = b1 & 0x80, b1 & 0x0F
            ln = b2 & 0x7F
            if ln == 126:
                ln = int.from_bytes(await self.r.readexactly(2), "big")
            elif ln == 127:
                ln = int.from_bytes(await self.r.readexactly(8), "big")
            if ln > MAX_FRAME:
                raise Closed()
            mask = await self.r.readexactly(4) if b2 & 0x80 else None
            data = await self.r.readexactly(ln) if ln else b""
            if mask:
                data = bytes(b ^ mask[i & 3] for i, b in enumerate(data)) if ln < 4096 else _unmask(data, mask)
            if op == 8:
                try:
                    await self._frame(8, b"")
                except Exception:
                    pass
                return None
            if op == 9:
                await self._frame(10, data)
                continue
            if op == 10:
                continue
            if op in (1, 2):
                first, buf = op, data
            elif op == 0:
                buf += data
            if len(buf) > MAX_FRAME:
                raise Closed()
            if fin and first:
                return buf.decode("utf-8", "replace")


def _unmask(data, mask):
    n = len(data)
    m = (mask * (n // 4 + 1))[:n]
    return (int.from_bytes(data, "big") ^ int.from_bytes(m, "big")).to_bytes(n, "big")

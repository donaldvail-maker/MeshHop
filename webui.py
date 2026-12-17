"""MeshTerm remote access: read and send messages, see nodes and change settings from a browser
on the same network. Off until it's switched on (dashboard: System > Remote access, or /remote on).

Plain asyncio HTTP server - no extra packages. Password-protected; sessions are cookies.
"""
import asyncio
import hashlib
import hmac
import json, gzip, hashlib, contextvars
import os
import secrets
import socket
import time
from urllib.parse import urlsplit, parse_qs

SESSION_DAYS = 30
MAX_BODY = 16384


def hash_password(pw, salt=None, iters=120_000):
    salt = salt or secrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), iters).hex()
    return f"pbkdf2-{iters}-{salt}-{h}"


def check_password(pw, stored):
    try:
        _, iters, salt, h = stored.split("-")
        return hmac.compare_digest(hash_password(pw, salt, int(iters)), stored)
    except (ValueError, AttributeError):
        return False


def local_ips():
    """The Pi's LAN addresses (best guess, no network traffic)."""
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.append(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    return [ip for ip in ips if not ip.startswith("127.")]


def urls(port):
    host = socket.gethostname()
    out = [f"http://{ip}:{port}" for ip in local_ips()]
    out.append(f"http://{host}.local:{port}")
    return out


# Home-screen / browser icons (radar + mesh) - PNG files shipped next to this file
ICON_FILES = ("apple-touch-icon.png", "icon-192.png", "icon-512.png", "favicon.png")
_icon_cache = {}


def icon_bytes(name):
    if name not in _icon_cache:
        try:
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), name), "rb") as f:
                _icon_cache[name] = f.read()
        except OSError:
            _icon_cache[name] = None
    return _icon_cache[name]


_REQ = contextvars.ContextVar("mt_req", default={})
_GZ = {}          # etag -> gzipped page (cached)


class WebUI:
    def __init__(self, app, core):
        self.app, self.core = app, core
        self.server, self.port = None, None
        self.fails = []            # times of recent wrong passwords
        self.spath = os.path.join(core.DATA_DIR, "web-sessions.json")
        self.sessions = self._load_sessions()  # sha256(token) -> expiry
        self.error = ""
        self._urls = (None, [])

    # ---------------- settings
    def wanted(self):
        cfg = self.core.CFG
        on = (cfg.get("web_enabled", "no") or "no").lower() in ("yes", "on", "true", "1")
        try:
            port = int(cfg.get("web_port", "8080") or 8080)
        except ValueError:
            port = 8080
        offline = getattr(self.core, "offline_mode", lambda: False)()   # offline mode: no network serving
        return (on and bool(cfg.get("web_pass", "")) and not offline), port

    def status(self):
        on, port = self.wanted()
        if self.server:
            if time.time() - getattr(self, "_urls_t", 0) > 10 or self._urls[0] != self.port:
                self._urls, self._urls_t = (self.port, urls(self.port)), time.time()
            return {"on": True, "port": self.port, "urls": self._urls[1], "error": ""}
        return {"on": False, "port": port, "urls": [], "error": self.error if on else ""}

    async def loop(self):
        while True:
            want, port = self.wanted()
            if self.server and (not want or port != self.port):
                self.server.close()
                try:
                    await self.server.wait_closed()
                except Exception:
                    pass
                self.server = None
                self.core.log("remote access stopped")
            if want and not self.server:
                try:
                    self.server = await asyncio.start_server(self.handle, host="0.0.0.0", port=port,
                                                             reuse_address=True)
                    self.port, self.error = port, ""
                    self.core.log(f"remote access on port {port}")
                except OSError as e:
                    if self.error != str(e):
                        self.core.log(f"remote access could not start on port {port}: {e}")
                    self.error = f"Port {port} is not available ({e.strerror or e})"
            await asyncio.sleep(3)

    # ---------------- sessions
    def _load_sessions(self):
        try:
            with open(self.spath) as f:
                d = json.load(f)
            now = time.time()
            return {k: v for k, v in d.items() if v > now}
        except (OSError, ValueError):
            return {}

    def _save_sessions(self):
        tmp = self.spath + ".tmp"
        try:
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump(self.sessions, f)
            os.replace(tmp, self.spath)
        except OSError as e:
            self.core.log(f"web sessions not saved: {e}")

    def logout_all(self):
        """Called when the password changes."""
        self.sessions = {}
        self._save_sessions()

    def authed(self, headers):
        for part in headers.get("cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "mt_session" and v:
                exp = self.sessions.get(hashlib.sha256(v.encode()).hexdigest())
                return bool(exp and exp > time.time())
        return False

    # ---------------- HTTP
    async def handle(self, reader, writer):
        try:
            while True:
                try:
                    line = await asyncio.wait_for(reader.readline(), timeout=30)
                except asyncio.TimeoutError:
                    break
                if not line:
                    break
                parts = line.decode("latin-1").split()
                if len(parts) < 2:
                    break
                method, target = parts[0].upper(), parts[1]
                headers = {}
                while True:
                    h = await asyncio.wait_for(reader.readline(), timeout=10)
                    if h in (b"\r\n", b"\n", b""):
                        break
                    k, _, v = h.decode("latin-1").partition(":")
                    headers[k.strip().lower()] = v.strip()
                n = int(headers.get("content-length", "0") or 0)
                if n > MAX_BODY:
                    await self.send(writer, 413, {"error": "too large"})
                    break
                body = await reader.readexactly(n) if n else b""
                _REQ.set(headers)
                peer = (writer.get_extra_info("peername") or ("?",))[0]
                try:
                    if await self.route(writer, method, target, headers, body, peer) == "close":
                        break
                except Exception as e:
                    self.core.log(f"web error {method} {target}: {e!r}")
                    await self.send(writer, 500, {"error": "internal error"})
                if headers.get("connection", "").lower() == "close":
                    break
        except (ConnectionError, asyncio.IncompleteReadError, asyncio.TimeoutError, ValueError):
            pass
        finally:
            try:
                writer.close()
            except Exception:
                pass

    async def send(self, writer, code, data, ctype="application/json", extra=()):
        rq = _REQ.get()
        etag = None
        if ctype == "application/json" or isinstance(data, (dict, list)):
            body = json.dumps(data, separators=(",", ":")).encode()
        else:
            body = data if isinstance(data, bytes) else data.encode()
            if ctype == "text/html" and code == 200 and len(body) > 4096:          # the app page: cache it
                etag = '"' + hashlib.md5(body).hexdigest()[:16] + '"'
                if rq.get("if-none-match") == etag:
                    writer.write(("HTTP/1.1 304 Not Modified\r\nETag: " + etag + "\r\nCache-Control: no-cache\r\n\r\n").encode())
                    return await writer.drain()
                extra = (*extra, "ETag: " + etag, "Cache-Control: no-cache")
        gz = False
        if len(body) > 1200 and "gzip" in rq.get("accept-encoding", "") and (ctype.startswith(("text/", "application/json", "application/javascript")) or ctype == "application/json"):
            if etag and etag in _GZ:
                body = _GZ[etag]
            else:
                z = gzip.compress(body, 6 if etag else 3)
                if etag:
                    _GZ.clear(); _GZ[etag] = z
                body = z
            gz = True
        if gz:
            extra = (*extra, "Content-Encoding: gzip", "Vary: Accept-Encoding")
        reason = {200: "OK", 400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found",
                  413: "Too Large", 429: "Too Many Requests", 500: "Error"}.get(code, "OK")
        head = [f"HTTP/1.1 {code} {reason}", f"Content-Type: {ctype}; charset=utf-8",
                f"Content-Length: {len(body)}", *(() if any(e.startswith("Cache-Control") for e in extra) else ("Cache-Control: no-store",)), "X-Frame-Options: DENY",
                "X-Content-Type-Options: nosniff", "Referrer-Policy: strict-origin-when-cross-origin", *extra]
        writer.write(("\r\n".join(head) + "\r\n\r\n").encode() + body)
        await writer.drain()

    async def route(self, writer, method, target, headers, body, peer):
        u = urlsplit(target)
        path, q = u.path, parse_qs(u.query)
        feed = getattr(self.app, "screen_feed", None)
        if method == "GET" and path in ("/", "/index.html", "/app"):
            return await self.send(writer, 200, APP_PAGE, "text/html")       # the phone/tablet app
        if method == "GET" and path == "/screen":
            return await self.send(writer, 200, SCREEN_PAGE if feed else PAGE, "text/html")   # live picture of the Pi
        if method == "GET" and path == "/simple":
            return await self.send(writer, 200, PAGE, "text/html")
        if method == "GET" and path == "/manifest.json":
            return await self.send(writer, 200, {"name": "MeshTerm", "short_name": "MeshTerm", "display": "standalone",
                                                 "background_color": "#111316", "theme_color": "#111316",
                                                 "start_url": "/", "icons": [
                                                     {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
                                                     {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png",
                                                      "purpose": "any maskable"}]}, "application/manifest+json")
        if method == "GET" and (path.lstrip("/") in ICON_FILES or path in ("/favicon.ico", "/apple-touch-icon-precomposed.png")):
            name = {"favicon.ico": "favicon.png", "apple-touch-icon-precomposed.png": "apple-touch-icon.png"}.get(
                path.lstrip("/"), path.lstrip("/"))
            data = icon_bytes(name)
            if not data:
                return await self.send(writer, 404, {"error": "no icon"})
            return await self.send(writer, 200, data, "image/png", extra=("Cache-Control: public, max-age=604800",))
        if not path.startswith("/api/"):
            return await self.send(writer, 404, {"error": "not found"})
        if method == "POST":
            # only our own page may post (blocks cross-site form tricks)
            if headers.get("x-meshterm") != "1":
                return await self.send(writer, 403, {"error": "forbidden"})
            try:
                data = json.loads(body or b"{}")
            except ValueError:
                return await self.send(writer, 400, {"error": "bad json"})
        else:
            data = {}
        if path == "/api/login" and method == "POST":
            return await self.login(writer, data, peer)
        if not self.authed(headers):
            return await self.send(writer, 401, {"error": "login"})
        if path == "/api/logout" and method == "POST":
            for part in headers.get("cookie", "").split(";"):
                k, _, v = part.strip().partition("=")
                if k == "mt_session":
                    self.sessions.pop(hashlib.sha256(v.encode()).hexdigest(), None)
            self._save_sessions()
            return await self.send(writer, 200, {"ok": True},
                                   extra=("Set-Cookie: mt_session=; Max-Age=0; Path=/; HttpOnly; SameSite=Strict",))
        if path.startswith("/api/tile/") and method == "GET":
            return await self.tile(writer, path)
        if path == "/api/screen" and method == "GET":
            return await self.send(writer, 200, feed.feed_info() if feed else {"error": "no screen"})
        if path == "/api/stream" and method == "GET":
            if not feed:
                return await self.send(writer, 404, {"error": "no screen"})
            return await self.stream(writer, feed)
        if path == "/api/frame" and method == "GET":
            if not feed:
                return await self.send(writer, 404, {"error": "no screen"})
            try:
                after = int((q.get("after") or ["-1"])[0])
            except ValueError:
                after = -1
            return await self.frame(writer, feed, after)
        if path == "/api/input" and method == "POST":
            if feed:
                ev = data.get("events")
                if isinstance(ev, list):
                    feed.push_input([e for e in ev if isinstance(e, dict)])
            return await self.send(writer, 200, {"ok": True})
        if path == "/api/state" and method == "GET":
            return await self.send(writer, 200, self.state(lite=bool(q.get("lite"))))
        if path == "/api/wait" and method == "GET":          # long poll: returns as soon as something changes
            old = (q.get("sig") or [""])[0]
            t0 = time.time()
            while time.time() - t0 < 25 and self.sig() == old:
                await asyncio.sleep(0.25)
            return await self.send(writer, 200, {"sig": self.sig()})
        if path == "/api/nodes" and method == "GET":
            return await self.send(writer, 200, self.nodes())
        if path == "/api/node" and method == "GET":
            return await self.send(writer, *self.node((q.get("key") or [""])[0]))
        if path == "/api/info" and method == "GET":
            return await self.send(writer, 200, self.info())
        if path == "/api/dm" and method == "POST":
            ct = self.find((str(data.get("key", ""))))
            if not ct:
                return await self.send(writer, 404, {"error": "Unknown node"})
            c = self.app.conv("dm:" + ct["public_key"][:12], self.app.cname(ct), "dm", contact=ct)
            self.app.reorder()
            self.app.dirty = True
            return await self.send(writer, 200, {"key": c.key})
        if path == "/api/fav" and method == "POST":
            ct = self.find(str(data.get("key", "")))
            if not ct:
                return await self.send(writer, 404, {"error": "Unknown node"})
            return await self.send(writer, 200, {"msg": self.app.toggle_fav(ct["public_key"], self.app.cname(ct)),
                                                 "fav": self.app.is_fav(ct["public_key"])})
        if path == "/api/nick" and method == "POST":
            ct = self.find(str(data.get("key", "")))
            if not ct:
                return await self.send(writer, 404, {"error": "Unknown node"})
            msg = self.app.set_nick(ct["public_key"], str(data.get("nick", ""))[:31])
            self.app.dirty = True
            return await self.send(writer, 200, {"msg": msg})
        if path == "/api/away" and hasattr(self.app, "away_cmd"):
            a = self.app
            if method == "POST":
                act = str(data.get("action", ""))
                if a.away_busy:
                    return await self.send(writer, 409, {"error": "Busy - try again in a moment"})
                if act == "setup":
                    asyncio.create_task(a.away_setup())
                elif act in ("up", "down", "logout"):
                    asyncio.create_task(a.away_cmd(act))
                else:
                    return await self.send(writer, 400, {"error": "unknown action"})
                await asyncio.sleep(0.3)
            elif time.time() - getattr(a, "away_t", 0) > 8 and not a.away_busy:
                asyncio.create_task(a.away_cmd("status"))
            return await self.send(writer, 200, dict(a.away or {}, busy=a.away_busy, msg=a.away_msg,
                                                     url=a.away_url(), web_on=self.app.web_status()["on"],
                                                     offline=self.core.offline_mode()))
        if path == "/api/notify" and hasattr(self.app, "notify_settings"):
            if method == "POST":
                if data.get("test"):
                    ns = self.app.notify_settings()
                    if not ns["topic"]:
                        return await self.send(writer, 400, {"error": "Turn notifications on first"})
                    if ns["offline"]:
                        return await self.send(writer, 400, {"error": "The Pi is in offline mode"})
                    self.app.notify_msg(self.core.Conv("dm:test", "MeshTerm", "dm"), "MeshTerm",
                                        "Test notification - it works!", test=True)
                    return await self.send(writer, 200, dict(ns, msg="Test sent"))
                ns = self.app.notify_configure(mode=data.get("mode"), text=data.get("text"),
                                               new_topic=bool(data.get("new_topic")))
                return await self.send(writer, 200, ns)
            return await self.send(writer, 200, self.app.notify_settings())
        if path == "/api/autorc" and method == "POST":
            key = str(data.get("key", ""))
            c = self.app.convs.get(key)
            if not c or c.kind != "dm":
                return await self.send(writer, 404, {"error": "Only for direct-message chats"})
            msg = self.app.set_auto_rc(key, bool(data.get("on")))
            return await self.send(writer, 200, {"msg": msg, "on": self.app.auto_rc == key})
        if path == "/api/rcopt" and method == "POST":
            key = str(data.get("key", ""))
            c = self.app.convs.get(key)
            which = str(data.get("which", ""))
            if not c or c.kind != "dm" or which not in ("confirm", "show", "beep"):
                return await self.send(writer, 404, {"error": "Only for direct-message chats"})
            msg = self.app.set_rc_opt(key, which, bool(data.get("on")), c.label)
            return await self.send(writer, 200, {"msg": msg, "on": self.app.rc_opt(key, which)})
        if path == "/api/nocount" and method == "POST":
            key = str(data.get("key", ""))
            c = self.app.convs.get(key)
            if not c:
                return await self.send(writer, 404, {"error": "No such chat"})
            msg = self.app.toggle_nocount(key, c.label)
            return await self.send(writer, 200, {"msg": msg, "nocount": self.app.is_nocount(key)})
        if path == "/api/mute" and method == "POST":
            key = str(data.get("key", ""))
            c = self.app.convs.get(key)
            if not c or not hasattr(self.app, "toggle_mute"):
                return await self.send(writer, 404, {"error": "No such chat"})
            msg = self.app.toggle_mute(key, c.label)
            return await self.send(writer, 200, {"msg": msg, "muted": self.app.is_muted(key)})
        if path == "/api/sounds":
            a = self.app
            if not hasattr(a, "set_chat_sound"):
                return await self.send(writer, 404, {"error": "Sounds not available"})
            if method == "POST":
                if data.get("play"):
                    sid = str(data["play"])
                    if sid not in self.core.SOUND_NAMES:
                        return await self.send(writer, 400, {"error": "Unknown sound"})
                    ok = getattr(a, "chime_preview", lambda s: False)(sid)
                    return await self.send(writer, 200, {"msg": "Playing on the Pi" if ok else "The Pi has no speaker"})
                key = str(data.get("key", ""))
                c = a.convs.get(key)
                if key not in ("_dm", "_ch") and not c:
                    return await self.send(writer, 404, {"error": "No such chat"})
                msg = a.set_chat_sound(key, str(data.get("sound") or ""), c.label if c else "")
                return await self.send(writer, 200, {"msg": msg})
            key = (q.get("key") or [""])[0]
            c = a.convs.get(key)
            kind = c.kind if c else ("dm" if key == "_dm" else "ch")
            return await self.send(writer, 200, {
                "sounds": [{"id": k, "name": n, "notes": notes} for k, n, notes in self.core.SOUNDS],
                "chat": a.chat_sounds().get(key, "") if c else "", "kind": kind,
                "default": a.default_sound(kind), "muted": bool(c and a.is_muted(key)), "on": a.sound_on(),
                "nocount": bool(c and a.is_nocount(key)),
                **({"rc": {"confirm": a.rc_opt(key, "confirm"), "show": a.rc_opt(key, "show"),
                           "beep": a.rc_opt(key, "beep"), "auto": a.auto_rc == key},
                    "rc_help": {f"{k}:{int(v)}": t for (k, v), t in a.RC_HELP.items()},
                    "rc_auto": a.RC_AUTO, "rc_warn": a.RC_WARN} if c and c.kind == "dm" else {})})
        if path == "/api/msgs" and method == "GET":
            key = (q.get("key") or [""])[0]
            return await self.send(writer, 200, self.msgs(key))
        if path == "/api/send" and method == "POST":
            return await self.send(writer, *self.do_send(data))
        if path == "/api/resend" and method == "POST":
            c = self.app.convs.get(str(data.get("key", "")))
            m = getattr(self.app, "_by_id", {}).get(str(data.get("id", "")))
            if not c or m is None or not hasattr(self.app, "resend"):
                return await self.send(writer, 404, {"error": "Message not found"})
            asyncio.create_task(self.app.resend(c, m))
            return await self.send(writer, 200, {"msg": f"Resending to {c.name}..."})
        if path == "/api/tool" and method == "POST":
            ct = self.find(str(data.get("key", "")))
            tool = str(data.get("tool", ""))
            if not ct or tool not in ("ping", "trace", "status", "telemetry", "neighbours", "login", "cmd"):
                return await self.send(writer, 404, {"error": "Unknown node or tool"})
            arg = data.get("arg")
            asyncio.create_task(self.app.node_tool(ct.get("public_key", ""), tool,
                                                   None if arg in (None, "") and tool == "login" else arg,
                                                   bool(data.get("remember"))))
            return await self.send(writer, 200, {"msg": "Sent"})
        if path == "/api/rdash":
            a = self.app
            ct = self.find(str((q.get("key") or [""])[0] if method == "GET" else data.get("key", "")))
            if not ct or ct.get("type") not in (2, 3, 4):
                return await self.send(writer, 404, {"error": "Not a repeater, room or sensor"})
            pk = ct.get("public_key", "")
            if method == "POST":
                op = str(data.get("op", ""))
                if op == "open":
                    asyncio.create_task(a.rdash_open(pk))
                elif op == "login":
                    asyncio.create_task(a.rdash_open(pk, str(data.get("pwd") or ""), bool(data.get("remember")),
                                                     force=True))
                elif op == "refresh":
                    asyncio.create_task(a.rdash_refresh(pk))
                elif op == "group" and any(g[0] == data.get("id") for g in a.RSET):
                    asyncio.create_task(a.rdash_group(pk, str(data["id"])))
                elif op == "set" and data.get("k"):
                    k = str(data["k"])
                    if k != "tx" and not any(k == i[0] for g in a.RSET for i in g[3]):
                        return await self.send(writer, 400, {"error": "Unknown setting"})
                    ok = await a.rdash_set(pk, k, str(data.get("v", ""))[:60])
                    return await self.send(writer, 200 if ok else 400, {"ok": ok, "msg": getattr(a, "status", "")})
                elif op == "cmd" and any(c[0] == data.get("id") for c in a.RCMDS):
                    asyncio.create_task(a.rdash_cmd(pk, str(data["id"])))
                elif op == "cli" and str(data.get("cmd", "")).strip():
                    asyncio.create_task(a.cli(pk, str(data["cmd"]).strip()[:120]))
                elif op == "tool" and data.get("tool") in ("ping", "trace", "neighbours", "telemetry", "status"):
                    asyncio.create_task(a.node_tool(pk, str(data["tool"])))
                else:
                    return await self.send(writer, 400, {"error": "Unknown request"})
                return await self.send(writer, 200, {"ok": True})
            v = a.rdash_view(pk)
            v.update(name=a.cname(ct), type=ct.get("type"), route=a.route_text(ct) or "no route yet",
                     pk=pk[:6].upper(), saved=pk in a.logins(), connected=bool(a.connected),
                     lines=a.tool_lines(pk)[-80:],
                     nb=[{"name": a.hop_name(n.get("pubkey", "")[:8]), "snr": n.get("snr"),
                          "ago": int(n.get("secs_ago") or 0)} for n in (a.rdash_of(pk).get("neighbours") or [])[:20]])
            return await self.send(writer, 200, v)
        if path == "/api/toollog" and method == "GET":
            ct = self.find((q.get("key") or [""])[0])
            pk = (ct or {}).get("public_key", "")
            return await self.send(writer, 200, {"lines": self.app.tool_lines(pk), "saved": pk in self.app.logins(),
                                                 "server": (ct or {}).get("type") in (2, 3, 4)})
        if path == "/api/packets" and method == "GET":
            a = self.app
            num = lambda k: float(q[k][0]) if q.get(k) and q[k][0] else None   # noqa: E731
            win = num("win")
            win = 600 if win is None else int(win)
            pk, more = a.packet_page(since=num("since"), before=num("before"),
                                     limit=min(500, int(num("limit") or 300)), kind=(q.get("type") or [None])[0])
            return await self.send(writer, 200, {"stats": a.packet_stats(win), "names": a.PKT_NAMES, "packets": pk,
                                                 "more": more, "total": len(a.packets),
                                                 "oldest": a.packets[0]["ts"] if a.packets else None})
        if path == "/api/read" and method == "POST":
            c = self.app.convs.get(str(data.get("key", "")))
            if c:
                c.unread = 0
                self.app.dirty = True
            return await self.send(writer, 200, {"ok": True})
        if path == "/api/advert" and method == "POST":
            asyncio.create_task(self.app.advert(flood=not (data or {}).get("zero")))
            return await self.send(writer, 200, {"ok": True})
        if path == "/api/report" and method == "POST":
            ok, msg = await self.app.send_report(str(data.get("note", ""))[:2000])
            return await self.send(writer, 200 if ok else 400, {"ok": ok, "msg": msg})
        if path == "/api/nodebackups" and method == "GET":
            return await self.send(writer, 200, {"list": [{"name": f[0], "saved": f[1], "nodes": f[2], "favs": f[3]}
                                                          for f in self.app.list_node_backups()[:14]]})
        if path == "/api/nodebackup" and method == "POST":
            return await self.send(writer, 200, {"ok": True, "msg": self.app.backup_nodes()})
        if path == "/api/noderestore" and method == "POST":
            msg = self.app.restore_nodes(str(data.get("name", ""))[:80])
            return await self.send(writer, 200, {"ok": True, "msg": msg})
        if path == "/api/request" and method == "POST":
            note = str(data.get("note", "")).strip()[:2000]
            if not note:
                return await self.send(writer, 400, {"ok": False, "msg": "Write what you'd like first"})
            asyncio.create_task(self.app.send_request(note))
            return await self.send(writer, 200, {"ok": True, "msg": "Sending your request..."})
        if path == "/api/noderoute" and method == "POST":
            ct = self.find(str(data.get("key", "")))
            if not ct:
                return await self.send(writer, 404, {"error": "Unknown node"})
            asyncio.create_task(self.app.contact_reset_path(ct))
            return await self.send(writer, 200, {"msg": "Route reset - the next message finds a fresh one"})
        if path == "/api/find" and method == "GET":
            qs = (q.get("q") or [""])[0].strip()
            res = self.app.search_msgs(qs, 100) if qs else []
            return await self.send(writer, 200, {"q": qs, "res": [
                {"ts": r[0], "chat": r[1], "who": r[2], "text": r[3], "out": r[4] == "out"} for r in res]})
        if path == "/api/clog" and method == "POST":
            self.core.dlog("web client: %s" % str(data.get("m", ""))[:300])
            return await self.send(writer, 200, {"ok": True})
        if path == "/api/settings2" and method == "GET":
            return await self.send(writer, 200, {"rows": self.settings_list()})
        if path == "/api/settings2" and method == "POST":
            await self.settings_apply(str(data.get("id") or ""), str(data.get("value") or ""))
            return await self.send(writer, 200, {"rows": self.settings_list(), "msg": getattr(self.app, "status", "")})
        if path == "/api/settings" and method == "GET":
            s = self.app.settings_now()
            s["connected"] = bool(self.app.connected)
            return await self.send(writer, 200, s)
        if path == "/api/settings" and method == "POST":
            ok, msg = await self.save_settings(data)
            return await self.send(writer, 200 if ok else 400, {"ok": ok, "msg": msg})
        return await self.send(writer, 404, {"error": "not found"})

    async def tile(self, writer, path):
        """Map tiles for the phone app: from the Pi's own tile cache, fetched (and cached) when missing."""
        try:
            z, x, y = (int(v) for v in path[10:].removesuffix(".png").split("/"))
            assert 0 <= z <= 19 and 0 <= x < 2 ** z and 0 <= y < 2 ** z
        except Exception:
            return await self.send(writer, 404, {"error": "bad tile"})
        p = os.path.join(self.core.DATA_DIR, "tiles", str(z), str(x), f"{y}.png")
        if not os.path.exists(p) and not getattr(self.core, "offline_mode", lambda: False)():
            if not hasattr(self, "_tile_sem"):
                self._tile_sem = asyncio.Semaphore(4)
            async with self._tile_sem:
                try:
                    await asyncio.to_thread(self._fetch_tile, z, x, y, p)
                except Exception:
                    pass
        try:
            with open(p, "rb") as f:
                data = f.read()
        except OSError:
            return await self.send(writer, 404, {"error": "no tile"})
        return await self.send(writer, 200, data, "image/png", extra=("Cache-Control: private, max-age=604800",))

    def _fetch_tile(self, z, x, y, p):
        import urllib.request
        if os.path.exists(p):
            return
        url = self.core.CFG.get("map_tiles", "https://tile.openstreetmap.org/{z}/{x}/{y}.png").format(z=z, x=x, y=y)
        req = urllib.request.Request(url, headers={"User-Agent": "MeshTerm/1.0 (personal MeshCore terminal; Raspberry Pi)"})
        with urllib.request.urlopen(req, timeout=8) as r:
            data = r.read()
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p + ".tmp", "wb") as f:
            f.write(data)
        os.replace(p + ".tmp", p)

    async def frame(self, writer, feed, after):
        """The next screen image newer than `after` (waits up to 6 s for the screen to change)."""
        feed.view_t = time.time()
        if after < 0:
            feed.cap_drawn = -1                 # first frame for this browser: grab one now
        t0 = time.time()
        while time.time() - t0 < 6:
            feed.view_t = time.time()
            if getattr(feed, "frame_seq", 0) > after and getattr(feed, "frame", None):
                break
            await asyncio.sleep(0.03)
        else:
            feed.cap_drawn = -1                 # nothing changed: send the current screen again
            t1 = time.time()
            seq0 = getattr(feed, "frame_seq", 0)
            while getattr(feed, "frame_seq", 0) == seq0 and time.time() - t1 < 2:
                await asyncio.sleep(0.03)
        data = getattr(feed, "frame", None) or b""
        if not data:
            return await self.send(writer, 503, {"error": "no picture yet"})
        boxes = ";".join(f"{r.x},{r.y},{r.w},{r.h}" for r in list(getattr(feed, "type_rects", []) or [])[:20])
        await self.send(writer, 200, data, "image/jpeg", extra=(f"X-Seq: {getattr(feed, 'frame_seq', 0)}",
                                                                 f"X-Inputs: {boxes}"))

    async def stream(self, writer, feed):
        """The Pi's screen as an MJPEG stream (a JPEG each time the screen changes)."""
        writer.write(("HTTP/1.1 200 OK\r\nContent-Type: multipart/x-mixed-replace; boundary=mtframe\r\n"
                      "Cache-Control: no-store\r\nX-Content-Type-Options: nosniff\r\nConnection: close\r\n\r\n").encode())
        await writer.drain()
        feed.viewers = getattr(feed, "viewers", 0) + 1
        feed.cap_drawn = -1          # send a frame straight away
        seq, idle = -1, 0.0
        try:
            while True:
                cur = getattr(feed, "frame_seq", 0)
                if cur != seq and getattr(feed, "frame", None):
                    seq, data = cur, feed.frame
                    writer.write(b"--mtframe\r\nContent-Type: image/jpeg\r\nContent-Length: " +
                                 str(len(data)).encode() + b"\r\n\r\n" + data + b"\r\n")
                    await asyncio.wait_for(writer.drain(), timeout=20)
                    idle = 0.0
                else:
                    await asyncio.sleep(0.04)
                    idle += 0.04
                    if idle > 4:           # nothing changed for a while: resend so the browser knows we're alive
                        feed.cap_drawn = -1
                        idle = 0.0
        except (ConnectionError, asyncio.TimeoutError, OSError):
            pass
        finally:
            feed.viewers = max(0, getattr(feed, "viewers", 1) - 1)
        return "close"

    async def login(self, writer, data, peer):
        now = time.time()
        self.fails = [t for t in self.fails if now - t < 300]
        if len(self.fails) >= 8:
            return await self.send(writer, 429, {"error": "Too many wrong passwords - wait 5 minutes"})
        pw = str(data.get("password", ""))
        stored = self.core.CFG.get("web_pass", "")
        ok = await asyncio.get_running_loop().run_in_executor(None, check_password, pw, stored)
        if not ok:
            self.fails.append(now)
            self.core.log(f"web login failed from {peer}")
            await asyncio.sleep(1)
            return await self.send(writer, 401, {"error": "Wrong password"})
        token = secrets.token_urlsafe(32)
        self.sessions[hashlib.sha256(token.encode()).hexdigest()] = now + SESSION_DAYS * 86400
        self._save_sessions()
        self.core.log(f"web login from {peer}")
        cookie = f"mt_session={token}; Max-Age={SESSION_DAYS * 86400}; Path=/; HttpOnly; SameSite=Strict"
        return await self.send(writer, 200, {"ok": True}, extra=(f"Set-Cookie: {cookie}",))

    # ---------------- data
    def sig(self):
        """A short fingerprint of everything the app shows live: when it changes, the app refreshes."""
        a = self.app
        parts = [str(bool(a.connected)), a.status or "", a.node_name or "", str(len(a.convs)), json.dumps(getattr(a, "rcopts", dict)(), sort_keys=True)]
        for c in a.order:
            tail = "".join((m.get("st") or "-")[:1] for m in list(c.msgs)[-4:])
            parts.append(f"{c.key}:{len(c.msgs)}:{c.unread}:{tail}")
        return hashlib.sha1("|".join(parts).encode()).hexdigest()[:16]

    def find(self, key):
        key = key.strip().lower()
        if len(key) < 6:
            return None
        return next((ct for ct in self.app.all_contacts() if (ct.get("public_key") or "").lower().startswith(key)), None)

    def node_row(self, ct):
        a = self.app
        pk = ct.get("public_key") or ""
        return {"name": a.cname(ct), "real": ct.get("adv_name") or "", "key": pk[:12], "type": ct.get("type"),
                "heard": ct.get("last_advert") or 0, "hops": ct.get("out_path_len"),
                "lat": ct.get("adv_lat") or 0, "lon": ct.get("adv_lon") or 0,
                "fav": bool(a.is_fav(pk)) if hasattr(a, "is_fav") else False,
                "radio": bool(ct.get("_on_radio", True))}

    def nodes(self):
        a = self.app
        loc = a.self_loc
        return {"nodes": [self.node_row(ct) for ct in a.all_contacts()],
                "me": {"lat": loc[0], "lon": loc[1]} if loc else None, "now": time.time()}

    @staticmethod
    def core_scope(s):
        s = "".join(ch for ch in str(s or "").strip().lower() if ch.isalnum() or ch in "-_#")
        return ("#" + s.lstrip("#")) if s.strip("#") else ""

    def node(self, key):
        ct = self.find(key)
        if not ct:
            return 404, {"error": "Unknown node"}
        a = self.app
        row = self.node_row(ct)
        row.update(pk=ct.get("public_key") or "", route=a.route_text(ct), nick=a.nick(ct.get("public_key")) or "",
                   chat="dm:" + (ct.get("public_key") or "")[:12] in a.convs)
        url = self.core.contact_url(ct) if hasattr(self.core, "contact_url") else ""
        row["qr"] = url
        try:
            import qrcode
            q = qrcode.QRCode(border=0, error_correction=qrcode.constants.ERROR_CORRECT_L)
            q.add_data(url)
            q.make(fit=True)
            row["qrm"] = ["".join("1" if v else "0" for v in line) for line in q.get_matrix()]
        except Exception:
            row["qrm"] = []
        try:
            row["track"] = [[t["t"], t["la"], t["lo"]] for t in a.track(row["pk"], 40)]
        except Exception:
            row["track"] = []
        if row.get("type") in (1, 3) and hasattr(a, "delivery_line"):
            row["delivery"] = a.delivery_line("dm:" + row["pk"][:12])
        return 200, row

    def info(self):
        a = self.app
        now = time.time()
        if now - getattr(self, "_pi_t", 0) > 3:
            try:
                self._pi_x = a.pi_extra()
            except Exception:
                self._pi_x = {}
            self._pi_t = now
        st = dict(getattr(a, "stats", None) or {})
        hist = []
        try:
            hist = [h for h in a.signal_history() if now - h[0] < 3 * 3600][::6]   # one a minute
        except Exception:
            pass
        try:
            s = a.settings_now() if a.connected else {}
        except Exception:
            s = {}
        has_bat = None
        try:
            has_bat = a.battery_state()[0]
        except Exception:
            pass
        return {"node": a.node_name, "connected": bool(a.connected), "batt": a.batt, "has_battery": has_bat, "power": list(a.power_overall()),
                "stats": {k: v for k, v in st.items() if isinstance(v, (int, float, str)) or v is None},
                "radio": dict({k: s.get(k) for k in ("freq", "bw", "sf", "cr", "tx_power")},
                              path_hash=(getattr(a, "radio_cfg", None) or {}).get("path_hash"),
                              multi_acks=(getattr(a, "radio_cfg", None) or {}).get("multi_acks"),
                              model=(getattr(a, "dev_info", None) or {}).get("model"),
                              fw=((getattr(a, "dev_info", None) or {}).get("ver") or "").split("-")[0]),
                "pi": dict(getattr(a, "pi", {}) or {}, **self._pi_x), "signal": hist, "gauge": a.traffic_gauge(),
                "version": self.core.installed_version(), "offline": getattr(self.core, "offline_mode", lambda: False)(),
                "sound": a.sound_on() if hasattr(a, "sound_on") else None, "now": now}

    # ---------------- the same switches as the Settings tab on the Pi
    THEMES = ("normal", "dark", "night", "tokyo", "nord", "gruvbox", "rose", "green", "amber", "light")
    SKINS = ("classic", "glass", "minimal")
    LAYOUTS = ("default", "current", "modern", "messages", "quiet", "wall")

    def settings_list(self):
        a, c = self.app, self.core
        cfg = c.CFG
        con = bool(a.mc)
        rows = []
        sec = lambda t: rows.append({"sec": t})                                               # noqa: E731
        row = lambda i, l, d, k, v, ok=True: rows.append(dict(id=i, label=l, desc=d, kind=k, value=v, ok=ok))  # noqa: E731
        sec("Appearance")
        row("theme", "Theme", "Colours of the Pi's dashboard", "ch", cfg.get("theme", "normal"))
        row("skin", "Look", "Classic, glass or minimal", "ch", cfg.get("skin", "classic"))
        row("layout", "Layout", "How the Home tiles are arranged", "ch", cfg.get("layout") or "default")
        _ss = str(cfg.get("screen_sleep", "30")).strip().lower()
        row("scrsleep", "Screen sleep", "Blanks the Pi's screen after no input. Any key or mouse move wakes it", "sel",
            _ss if _ss.isdigit() and int(_ss) > 0 else "off")
        sec("Messaging")
        row("blaster", "RF Blaster", "Floods every try, 4 sends, faster retries. More airtime.", "tog", a.blaster())
        row("autoadv", "Auto advert", "Send a flood advert on a schedule", "ch", a.auto_advert_label())
        sec("Tracking")
        row("trkrec", "Record node trails", "Save a node's position each time it moves 15 m or more (last 300 points each)", "tog",
            str(cfg.get("track_record", "off")).strip().lower() == "on")
        row("trkshow", "Show trails", "On the Pi's map: off, the selected node, or all nodes", "ch", str(cfg.get("track_show", "off")).strip().capitalize())
        row("trkclear", "Clear trails", "Delete every saved trail", "ch", "Tap to clear")
        sec("Radio privacy")
        row("telemetry_mode_base", "Share telemetry", "Who can ask for battery and status", "ch", a.rparam("telemetry_mode_base"), con)
        row("telemetry_mode_loc", "Share location in telemetry", "Who sees where this radio is", "ch", a.rparam("telemetry_mode_loc"), con)
        row("telemetry_mode_env", "Share sensor readings", "Who sees temperature and other sensors", "ch", a.rparam("telemetry_mode_env"), con)
        row("adv_loc_policy", "Location in adverts", "Put this radio's position in its adverts", "tog", a.rparam("adv_loc_policy") == "on", con)
        row("multi_acks", "Double ACKs", "Send each acknowledgement twice", "tog", a.rparam("multi_acks") == "on", con)
        sec("Auto-add contacts")
        for t in ("companion", "repeater", "room", "sensor"):
            row("aa_" + t, t.capitalize() + "s", "Add heard " + t + "s to contacts by themselves", "tog", a.autoadd_on(t))
        row("aahops", "Only within", "Skip nodes further away than this", "ch", "any distance" if not a.autoadd_hops() else f"{a.autoadd_hops()} hops")
        sec("Network")
        row("autoupd", "Auto-update", "Installs a new version after a 3 minute countdown on the Pi", "tog",
            str(cfg.get("auto_update", "on")).strip().lower() != "off")
        fw = getattr(a, "fw", None) or {}
        rows.append(dict(id="fw", label="Radio firmware", desc=a.fw_line() + ". Tap to check now", kind="ch",
                         value="update available" if fw.get("new") else "check", ok=True,
                         link=fw.get("flasher") if fw.get("new") else None))
        row("fwon", "Check radio firmware", "Looks for new MeshCore firmware twice a day", "tog", a.fw_on())
        sec("Diagnostics")
        row("verbose", "Extra logging", "Keeps a detailed log for bug reports", "tog", str(cfg.get("log_verbose", "on")).lower() != "off")
        return rows

    async def settings_apply(self, i, val=""):
        a, c = self.app, self.core
        cyc = lambda cur, names: names[(names.index(cur) + 1) % len(names)] if cur in names else names[0]   # noqa: E731
        c.dlog("web settings: %s" % i)
        if i == "theme":
            c.save_override({"theme": cyc(c.CFG.get("theme", "normal"), self.THEMES)})
        elif i == "skin":
            c.save_override({"skin": cyc(c.CFG.get("skin", "classic"), self.SKINS)})
        elif i == "layout":
            n = cyc(c.CFG.get("layout") or "default", self.LAYOUTS)
            c.save_override({"layout": "" if n == "default" else n})
        elif i.startswith("aa_"):
            a.autoadd_toggle(i[3:])
        elif i == "aahops":
            a.autoadd_hops_next()
        elif i == "trkrec":
            c.save_override({"track_record": "off" if str(c.CFG.get("track_record", "off")).strip().lower() == "on" else "on"})
        elif i == "trkshow":
            _o = ["off", "selected", "all"]; _m = str(c.CFG.get("track_show", "off")).strip().lower(); c.save_override({"track_show": _o[(_o.index(_m) + 1) % 3 if _m in _o else 1]})
        elif i == "trkclear":
            a.track_clear()
        elif i == "blaster":
            a.set_blaster(not a.blaster())
        elif i == "autoadv":
            order = ["off", "6h", "12h", "24h"]
            a.set_auto_advert(order[(order.index(a.auto_advert_label()) + 1) % 4])
        elif i == "scrsleep":
            opts = ["off", "1", "2", "5", "10", "15", "30", "60"]
            if val in opts:
                c.save_override({"screen_sleep": val})
                c.log("settings: screen sleep -> %s" % val)
        elif i == "autoupd":
            on = str(c.CFG.get("auto_update", "on")).strip().lower() != "off"
            c.save_override({"auto_update": "off" if on else "on"})
            c.log("settings: auto-update -> %s" % ("off" if on else "on"))
        elif i == "fw":
            asyncio.ensure_future(a.fw_check(manual=True))
        elif i == "fwon":
            on = a.fw_on()
            c.save_override({"fw_check": "off" if on else "on"})
            c.log("settings: radio firmware check -> %s" % ("off" if on else "on"))
        elif i == "verbose":
            on = str(c.CFG.get("log_verbose", "on")).lower() != "off"
            c.log("settings: extra logging -> %s" % ("off" if on else "on"))
            c.save_override({"log_verbose": "off" if on else "on"})
        elif i in a.RP_NAMES:
            await a.rparam_next(i)
        a.dirty = True

    def outpost_json(self):
        a = self.app
        d = a.outpost_data()
        now = time.time()
        cov = (getattr(a, "coverage", None) or [None])[-1]
        types = {1: "companion", 2: "repeater", 3: "room", 4: "sensor"}
        return {"mode": a.outpost(), "radio": a.rstats_line(),
                "stats": {"h1": d["h1"], "h24": d["h24"], "per_min": d["per_min"], "best": d["best"], "worst": d["worst"]},
                "rows": [{"name": n["name"] or "(unnamed)", "type": types.get(n["type"], "?"), "ago": int(now - n["ts"]),
                          "snr": n.get("snr"), "hops": n.get("hops")} for n in d["rows"][:60]],
                "relays": [{"h": h[:4], "n": n, "name": nm} for h, n, _, nm in d["relays"]],
                "feed": [a.op_feed_line(p) for p in d["feed"][:24]],
                "cov": ({"ago": int(now - cov["ts"]), "n": len(cov["heard"])} if cov else None)}

    def state(self, lite=False):
        a = self.app
        convs = []
        for c in a.order:
            last = a.last_shown(c)
            fav = c.kind == "dm" and hasattr(a, "is_fav") and a.is_fav(c.key[3:])
            convs.append({"key": c.key, "label": c.label, "kind": c.kind, "unread": c.unread, "fav": bool(fav),
                          "muted": bool(getattr(a, "is_muted", lambda k: False)(c.key)),
                          "autorc": c.key == getattr(a, "auto_rc", None),
                          "last": {"ts": last["ts"], "who": a.who_label(last, c),
                                   "text": self.core.display_text(last["text"])[:80],
                                   "dir": last["dir"]}
                          if last else None})
        if lite:
            loc = a.self_loc
            return {"node": a.node_name, "connected": bool(a.connected), "status": a.status, "sig": self.sig(),
                    "version": self.core.installed_version(), "convs": convs, "max_len": self.core.MAX_LEN, "theme": self.core.CFG.get("theme", "normal"),
                    "skin": self.core.CFG.get("skin", "classic"), "layout": self.core.CFG.get("layout") or "",
                    "me": {"lat": loc[0], "lon": loc[1]} if loc else None, "now": time.time()}
        nodes = []
        for ct in a.all_contacts():
            nodes.append({"name": a.cname(ct),
                          "key": (ct.get("public_key") or "")[:12], "type": ct.get("type"),
                          "heard": ct.get("last_advert") or 0, "hops": ct.get("out_path_len"),
                          "lat": ct.get("adv_lat") or 0, "lon": ct.get("adv_lon") or 0})
        loc = a.self_loc
        return {"node": a.node_name, "connected": bool(a.connected), "status": a.status,
                "version": self.core.installed_version(), "convs": convs, "nodes": nodes,
                "pending": len(a.pending), "me": {"lat": loc[0], "lon": loc[1]} if loc else None,
                "max_len": self.core.MAX_LEN, "now": time.time()}

    def msgs(self, key):
        c = self.app.convs.get(key)
        if not c:
            return {"msgs": []}
        out = [{"ts": m["ts"], "who": self.app.who_label(m, c), "text": m["text"], "dir": m["dir"], "st": m.get("st", ""),
                "snr": m.get("snr"), "hops": m.get("hops"), "id": m.get("id"), "route": m.get("route"),
                 "rc": m.get("rc"), "auto": m.get("auto"), "rcd": m.get("rcd")} for m in self.app.shown(c)[-200:]]
        return {"key": key, "label": c.label, "msgs": out}

    def do_send(self, data):
        a = self.app
        c = a.convs.get(str(data.get("key", "")))
        text = " ".join(str(data.get("text", "")).split("\n")).strip()
        if not c:
            return 404, {"error": "No such conversation"}
        if not text:
            return 400, {"error": "Empty message"}
        if len(text.encode()) > self.core.MAX_LEN * getattr(self.core, "MAX_PARTS", 1):
            return 400, {"error": f"Too long - {self.core.MAX_LEN * getattr(self.core, 'MAX_PARTS', 1)} characters max"}
        if text.startswith("/"):
            return 400, {"error": "Commands only work on the Pi itself"}
        c.unread = 0
        asyncio.create_task(a.send(c, text))
        return 200, {"ok": True}

    async def save_settings(self, d):
        a = self.app
        if not a.connected:
            return False, "The radio is not connected"
        cur = a.settings_now()
        try:
            name = str(d.get("name", cur["name"])).strip()
            if not name or len(name.encode()) > 31:
                raise ValueError("Name must be 1-31 characters")
            freq = float(d.get("freq", cur["freq"]))
            if not 137 <= freq <= 1020:
                raise ValueError("Frequency must be in MHz, e.g. 910.525")
            bw = float(d.get("bw", cur["bw"]))
            sf = int(d.get("sf", cur["sf"]))
            cr = int(d.get("cr", cur["cr"]))
            if not (5 <= sf <= 12 and 5 <= cr <= 8 and 7 <= bw <= 500):
                raise ValueError("Bandwidth, spreading factor or coding rate is out of range")
            tx = int(d.get("tx_power", cur["tx_power"]))
            mx = cur["max_tx_power"] or 30
            if not 1 <= tx <= mx:
                raise ValueError(f"TX power must be 1-{mx} dBm")
            lat = float(d.get("lat", cur["lat"]) or 0)
            lon = float(d.get("lon", cur["lon"]) or 0)
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                raise ValueError("Latitude must be -90..90 and longitude -180..180")
            ph = int(d.get("path_hash", cur["path_hash"]))
            if ph not in (1, 2, 3):
                raise ValueError("Path hash must be 1, 2 or 3 bytes")
        except (TypeError, ValueError) as e:
            msg = str(e)
            return False, msg if "must" in msg or "range" in msg else "Check the numbers"
        new = dict(name=name, freq=freq, bw=bw, sf=sf, cr=cr, tx_power=tx, lat=lat, lon=lon,
                   share_loc=bool(d.get("share_loc", cur["share_loc"])),
                   manual_add=bool(d.get("manual_add", cur["manual_add"])),
                   path_hash=ph, multi_acks=bool(d.get("multi_acks", cur["multi_acks"])),
                   scope=self.core_scope(d.get("scope", cur.get("scope", ""))))
        return await a.apply_settings(new)


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#120d2e">
<link rel="apple-touch-icon" href="/apple-touch-icon.png"><link rel="icon" type="image/png" href="/favicon.png">
<title>MeshTerm</title>
<style>
html{color-scheme:dark}*{scrollbar-width:thin;scrollbar-color:#333 transparent}::-webkit-scrollbar{width:10px;height:10px}::-webkit-scrollbar-track{background:transparent}::-webkit-scrollbar-thumb{background:#333;border-radius:10px}::-webkit-scrollbar-button{display:none}

:root{--bg:#0c0920;--panel:#1a1440;--panel2:#231b52;--line:#3a2f7a;--text:#ece9ff;--dim:#a79fd6;--faint:#6f66a6;
--cyan:#4fe3f0;--mag:#ff4fd8;--green:#46f0a0;--amber:#ffbf4f;--red:#ff5a7a;--purple:#a78bff}
*{box-sizing:border-box}html,body{margin:0;height:100%;background:var(--bg);color:var(--text);
font:16px/1.4 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif}
button,input,select{font:inherit;color:inherit}
#app{display:flex;flex-direction:column;height:100%;max-width:1100px;margin:0 auto}
header{display:flex;align-items:center;gap:10px;padding:10px 14px;border-bottom:1px solid var(--line);background:#120d2e}
header b{letter-spacing:.08em;color:var(--cyan)}#node{color:var(--dim);flex:1;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.pill{font-size:12px;padding:2px 8px;border-radius:99px;border:1px solid}
.ok{color:var(--green);border-color:var(--green)}.bad{color:var(--red);border-color:var(--red)}
nav{display:flex;border-bottom:1px solid var(--line)}nav button{flex:1;padding:11px 4px;background:none;border:0;
border-bottom:3px solid transparent;color:var(--dim);cursor:pointer}nav button.on{color:var(--text);border-color:var(--mag)}
main{flex:1;overflow:hidden;display:flex}section{flex:1;overflow:auto;display:none}section.on{display:flex;flex-direction:column}
.list{flex:1;overflow:auto}.row{display:flex;gap:10px;align-items:center;padding:12px 14px;border-bottom:1px solid #221a4e;cursor:pointer}
.row:hover{background:var(--panel)}.row .t{flex:1;min-width:0}.row .n{font-weight:600}.row .s{color:var(--dim);font-size:14px;
white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.badge{background:var(--mag);color:#000;border-radius:99px;
padding:0 8px;font-size:13px;font-weight:700}.ago{color:var(--faint);font-size:13px;white-space:nowrap}
#chat{flex:1;display:flex;flex-direction:column;min-height:0}#chathead{display:flex;align-items:center;gap:8px;padding:8px 10px;
border-bottom:1px solid var(--line)}#chathead b{flex:1}#msgs{flex:1;overflow:auto;padding:10px 12px}
.m{max-width:85%;margin:6px 0;padding:8px 11px;border-radius:12px;background:var(--panel);word-wrap:break-word}
.m.out{margin-left:auto;background:#2a1f63;border:1px solid #4a3a9a}.m .h{font-size:12px;color:var(--dim);margin-bottom:2px}
.m .h b{color:var(--cyan)}.m .st{font-size:12px;color:var(--faint);text-align:right}.m .st.fail{color:var(--red)}
form.send{display:flex;gap:8px;padding:10px;border-top:1px solid var(--line)}
input[type=text],input[type=password],input[type=number],select{background:#0f0b28;border:1px solid var(--line);border-radius:10px;padding:10px 12px;width:100%}
input:focus,select:focus{outline:none;border-color:var(--cyan)}
.btn{background:#20184a;border:1px solid var(--cyan);color:var(--cyan);border-radius:10px;padding:10px 16px;cursor:pointer;white-space:nowrap}
.btn.g{border-color:var(--green);color:var(--green)}.btn.d{border-color:var(--faint);color:var(--dim)}
.btn:disabled{opacity:.5}#count{font-size:12px;color:var(--faint);align-self:center}
.wide #chats{display:flex;flex-direction:row}.wide #convlist{max-width:340px;border-right:1px solid var(--line)}
#map{flex:1;min-height:300px}.leaflet-container{background:#0f0b28}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:14px;padding:16px}.grid label{font-size:13px;color:var(--dim);display:block;margin-bottom:4px}
.full{grid-column:1/-1}.note{color:var(--dim);font-size:14px}.err{color:var(--red)}.good{color:var(--green)}
#login{position:fixed;inset:0;background:var(--bg);display:flex;align-items:center;justify-content:center;z-index:9}
#login form{background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:26px;width:min(92vw,360px)}
#login h2{margin:0 0 4px;color:var(--cyan);letter-spacing:.08em}
.hidden{display:none!important}
@media(max-width:560px){.grid{grid-template-columns:1fr}}
</style></head><body>
<div id="login" class="hidden"><form onsubmit="return login(event)"><h2>MESHTERM</h2>
<p class="note">Enter the remote access password set on the Pi.</p>
<input type="password" id="pw" autocomplete="current-password" placeholder="Password" autofocus>
<p id="lerr" class="err"></p><button class="btn g" style="width:100%">Log in</button></form></div>
<div id="app">
<header><b>MESHTERM</b><span id="node"></span><span id="conn" class="pill bad">offline</span></header>
<nav><button data-t="chats" class="on">Chats</button><button data-t="nodes">Nodes</button>
<button data-t="maps">Map</button><button data-t="settings">Settings</button></nav>
<main>
<section id="chats" class="on"><div id="convlist" class="list"></div>
<div id="chat" class="hidden"><div id="chathead"><button class="btn d" onclick="closeChat()">‹</button><b id="ctitle"></b></div>
<div id="msgs"></div><form class="send" onsubmit="return sendMsg(event)"><input type="text" id="txt" autocomplete="off"
placeholder="Message" oninput="count()"><span id="count"></span><button class="btn g" id="sendb">Send</button></form></div></section>
<section id="nodes"><div class="list" id="nodelist"></div></section>
<section id="maps"><div id="map"></div><p class="note" id="mapnote" style="padding:0 14px"></p></section>
<section id="settings"><div class="grid">
<div class="full note">These are saved on the radio, exactly like the settings on the Pi's screen.</div>
<div><label>Node name</label><input type="text" id="s_name" maxlength="31"></div>
<div><label>TX power (dBm)</label><input type="number" id="s_tx_power"></div>
<div><label>Region preset</label><select id="s_preset" onchange="preset()"><option value="usa">USA / Canada</option><option value="custom">Custom</option></select></div>
<div><label>Frequency (MHz)</label><input type="text" id="s_freq"></div>
<div><label>Bandwidth (kHz)</label><select id="s_bw"></select></div>
<div><label>Spreading factor</label><select id="s_sf"></select></div>
<div><label>Coding rate</label><select id="s_cr"></select></div>
<div><label>Direct-message ACKs</label><select id="s_multi_acks"><option value="1">Double (more reliable)</option><option value="0">Single</option></select></div>
<div><label>Latitude</label><input type="text" id="s_lat" placeholder="e.g. 37.774900"></div>
<div><label>Longitude</label><input type="text" id="s_lon" placeholder="e.g. -122.419400"></div>
<div><label>Location in adverts</label><select id="s_share_loc"><option value="1">Shared</option><option value="0">Not shared</option></select></div>
<div><label>New nodes heard</label><select id="s_manual_add"><option value="0">Add automatically</option><option value="1">I choose (on the Pi)</option></select></div>
<div><label>Flood scope (region)</label><input type="text" id="s_scope" placeholder="e.g. #washington (blank = everywhere)"></div>
<div><label>Path hash size</label><select id="s_path_hash"><option value="1">1 byte</option><option value="2">2 bytes</option><option value="3">3 bytes</option></select></div>
<div class="full"><button class="btn g" onclick="saveSettings()">Save to radio</button>
<button class="btn" onclick="useHere()">Use this device's location</button>
<button class="btn" onclick="advert()">Send advert</button>
<button class="btn" onclick="advert(1)">Zero-hop advert</button>
<button class="btn" onclick="report()">Report a problem</button>
<button class="btn d" onclick="logout()">Log out</button></div>
<div class="full" id="smsg"></div></div></section>
</main></div>
<script>
const $=s=>document.querySelector(s);let S={},cur=null,lastMsgs="",map=null,markers=[],maxLen=133;
const USA=[910.525,62.5,7,5],BWS=[7.8,10.4,15.6,20.8,31.25,41.7,62.5,125,250,500];
function esc(t){return String(t).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function ago(ts){const s=Math.max(0,Date.now()/1000-ts);if(!ts)return"";if(s<60)return"now";if(s<3600)return Math.floor(s/60)+"m";
if(s<86400)return Math.floor(s/3600)+"h";return Math.floor(s/86400)+"d"}
async function api(path,body){const o=body===undefined?{}:{method:"POST",headers:{"Content-Type":"application/json","X-MeshTerm":"1"},body:JSON.stringify(body)};
const r=await fetch(path,o);if(r.status==401&&path!="/api/login"){$("#login").classList.remove("hidden");throw"login"}
const j=await r.json().catch(()=>({}));if(!r.ok)throw(j.error||j.msg||("Error "+r.status));return j}
async function login(e){e.preventDefault();$("#lerr").textContent="";try{await api("/api/login",{password:$("#pw").value});
$("#pw").value="";$("#login").classList.add("hidden");refresh()}catch(x){$("#lerr").textContent=x}return false}
async function logout(){await api("/api/logout",{});location.reload()}
document.querySelectorAll("nav button").forEach(b=>b.onclick=()=>tab(b.dataset.t));
function tab(t){document.querySelectorAll("nav button").forEach(b=>b.classList.toggle("on",b.dataset.t==t));
document.querySelectorAll("section").forEach(s=>s.classList.toggle("on",s.id==t));if(t=="maps")showMap();if(t=="settings")loadSettings()}
function wide(){document.body.classList.toggle("wide",innerWidth>800);if(innerWidth>800)$("#convlist").classList.remove("hidden")}
addEventListener("resize",wide);wide();
async function refresh(){try{S=await api("/api/state")}catch(x){return}maxLen=S.max_len||maxLen;
$("#node").textContent=S.node+"  ·  v"+S.version;const c=$("#conn");c.textContent=S.connected?"radio OK":"radio offline";c.className="pill "+(S.connected?"ok":"bad");
$("#convlist").innerHTML=S.convs.map(v=>`<div class="row" onclick="openChat('${esc(v.key)}')"><div class="t"><div class="n">${esc(v.label)}</div>
<div class="s">${v.last?esc((v.last.who=="me"?"You: ":v.kind=="ch"?v.last.who+": ":"")+v.last.text):"No messages yet"}</div></div>
${v.unread?`<span class="badge">${v.unread}</span>`:""}<span class="ago">${v.last?ago(v.last.ts):""}</span></div>`).join("")||'<p class="note" style="padding:14px">No conversations yet.</p>';
const types={1:"companion",2:"repeater",3:"room server",4:"sensor"};
$("#nodelist").innerHTML=S.nodes.slice().sort((a,b)=>b.heard-a.heard).map(n=>`<div class="row" onclick="openChat('dm:${esc(n.key)}')"><div class="t"><div class="n">${esc(n.name)}</div>
<div class="s">${types[n.type]||"node"} · ${n.hops<0||n.hops==null?"flood":n.hops==0?"direct":n.hops+" hops"}${n.lat?" · has location":""}</div></div><span class="ago">${n.heard?ago(n.heard):""}</span></div>`).join("")
+(S.pending?`<p class="note" style="padding:14px">${S.pending} new node(s) heard - add them on the Pi (Nodes &gt; Add contact).</p>`:"");
if(cur)loadMsgs();if(map)drawMarkers()}
async function openChat(k){if(!S.convs.find(c=>c.key==k)){alert("That node has no conversation yet - it appears once it's in the radio's contacts.");return}
cur=k;lastMsgs="";tab("chats");$("#chat").classList.remove("hidden");if(innerWidth<=800)$("#convlist").classList.add("hidden");
await loadMsgs();api("/api/read",{key:k}).catch(()=>{});$("#txt").focus();count()}
function closeChat(){cur=null;$("#chat").classList.add("hidden");$("#convlist").classList.remove("hidden")}
async function loadMsgs(){if(!cur)return;let d;try{d=await api("/api/msgs?key="+encodeURIComponent(cur))}catch(x){return}
$("#ctitle").textContent=d.label||cur;const sig=JSON.stringify(d.msgs);if(sig==lastMsgs)return;lastMsgs=sig;
const box=$("#msgs"),atEnd=box.scrollHeight-box.scrollTop-box.clientHeight<60;
box.innerHTML=d.msgs.map(m=>{const st={"ok":"✓✓ delivered","sent":"✓ sent","..":"sending…","?":"no reply","FAIL":"failed"}[m.st]||"";
const t=new Date(m.ts*1000).toLocaleTimeString([],{hour:"numeric",minute:"2-digit",hour12:true});
return `<div class="m ${m.dir}"><div class="h">${m.dir=="out"?"":"<b>"+esc(m.who)+"</b> · "}${t}${m.hops!=null?" · "+m.hops+" hops":""}${m.snr!=null?" · SNR "+m.snr:""}</div>
${esc(m.text)}${m.dir=="out"&&st?`<div class="st ${m.st=="FAIL"?"fail":""}">${st}</div>`:""}</div>`}).join("")||'<p class="note">No messages yet.</p>';
if(atEnd)box.scrollTop=box.scrollHeight}
function count(){const n=new TextEncoder().encode($("#txt").value).length;$("#count").textContent=n+"/"+maxLen;$("#sendb").disabled=n>maxLen}
async function sendMsg(e){e.preventDefault();const t=$("#txt").value.trim();if(!t||!cur)return false;
try{await api("/api/send",{key:cur,text:t});$("#txt").value="";count();setTimeout(loadMsgs,300)}catch(x){alert(x)}return false}
function showMap(){if(map){map.invalidateSize();return}if(!window.L){
const l=document.createElement("link");l.rel="stylesheet";l.href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css";document.head.appendChild(l);
const s=document.createElement("script");s.src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js";s.onload=showMap;
s.onerror=()=>{$("#mapnote").textContent="The map needs internet on this phone or computer. (The Pi's own screen has offline maps.)"};document.head.appendChild(s);return}
map=L.map("map");L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png",{maxZoom:18,attribution:"© OpenStreetMap contributors"}).addTo(map);
map.setView(S.me?[S.me.lat,S.me.lon]:[39.5,-98.35],S.me?10:4);drawMarkers(true)}
function drawMarkers(fit){markers.forEach(m=>m.remove());markers=[];const pts=[];
S.nodes.filter(n=>n.lat||n.lon).forEach(n=>{const m=L.circleMarker([n.lat,n.lon],{radius:7,color:"#000",weight:1,fillColor:n.type==2?"#4fe3f0":"#ffbf4f",fillOpacity:1})
.bindPopup(`<b>${esc(n.name)}</b><br>heard ${ago(n.heard)} ago`).addTo(map);markers.push(m);pts.push([n.lat,n.lon])});
if(S.me){markers.push(L.circleMarker([S.me.lat,S.me.lon],{radius:9,color:"#ff4fd8",weight:3,fillOpacity:.3}).bindPopup("This node").addTo(map));pts.push([S.me.lat,S.me.lon])}
if(fit&&pts.length>1)map.fitBounds(pts,{padding:[30,30],maxZoom:12});
$("#mapnote").textContent=markers.length?"":"No nodes have shared a location yet."}
function opts(id,list,lab){$(id).innerHTML=list.map(v=>`<option value="${v}">${lab(v)}</option>`).join("")}
opts("#s_bw",BWS,v=>v+" kHz");opts("#s_sf",[5,6,7,8,9,10,11,12],v=>"SF"+v);opts("#s_cr",[5,6,7,8],v=>"4/"+v);
function setSel(id,v){const e=$(id);if(![...e.options].some(o=>o.value==String(v))){const o=document.createElement("option");o.value=o.textContent=v;e.appendChild(o)}e.value=String(v)}
async function loadSettings(){let s;try{s=await api("/api/settings")}catch(x){return}
$("#smsg").innerHTML=s.connected?"":'<span class="err">The radio is not connected.</span>';
$("#s_name").value=s.name||"";$("#s_tx_power").value=s.tx_power||"";$("#s_tx_power").max=s.max_tx_power||30;$("#s_freq").value=s.freq?(+s.freq).toFixed(3):"";
setSel("#s_bw",+s.bw);setSel("#s_sf",s.sf);setSel("#s_cr",s.cr);$("#s_lat").value=s.lat?(+s.lat).toFixed(6):"";$("#s_lon").value=s.lon?(+s.lon).toFixed(6):"";
$("#s_multi_acks").value=s.multi_acks?1:0;$("#s_share_loc").value=s.share_loc?1:0;$("#s_manual_add").value=s.manual_add?1:0;$("#s_path_hash").value=s.path_hash||2;$("#s_scope").value=s.scope||"";
const u=[+s.freq,+s.bw,s.sf,s.cr];$("#s_preset").value=u.every((v,i)=>Math.abs(v-USA[i])<.0005)?"usa":"custom"}
function preset(){if($("#s_preset").value=="usa"){$("#s_freq").value=USA[0].toFixed(3);setSel("#s_bw",USA[1]);setSel("#s_sf",USA[2]);setSel("#s_cr",USA[3])}}
async function saveSettings(){const g=id=>$("#s_"+id).value;$("#smsg").textContent="Saving to the radio…";
try{const r=await api("/api/settings",{name:g("name"),tx_power:g("tx_power"),freq:g("freq"),bw:g("bw"),sf:g("sf"),cr:g("cr"),
lat:g("lat")||0,lon:g("lon")||0,multi_acks:g("multi_acks")=="1",share_loc:g("share_loc")=="1",manual_add:g("manual_add")=="1",path_hash:g("path_hash"),scope:$("#s_scope").value});
$("#smsg").innerHTML='<span class="good">'+esc(r.msg||"Saved")+'</span>'}catch(x){$("#smsg").innerHTML='<span class="err">'+esc(x)+'</span>'}}
function useHere(){if(!navigator.geolocation){alert("This browser can't share its location.");return}
navigator.geolocation.getCurrentPosition(p=>{$("#s_lat").value=p.coords.latitude.toFixed(6);$("#s_lon").value=p.coords.longitude.toFixed(6);
$("#smsg").textContent="Location filled in - press Save to radio."},e=>alert("Location not available: "+e.message+" (browsers only allow this on https or localhost)"))}
async function report(){const n=prompt("What happened? (optional) - this sends MeshTerm's logs to the developer.");if(n===null)return;
$("#smsg").textContent="Collecting logs and sending…";try{const r=await api("/api/report",{note:n});$("#smsg").innerHTML='<span class="good">'+esc(r.msg)+'</span>'}
catch(x){$("#smsg").innerHTML='<span class="err">'+esc(x)+'</span>'}}
async function advert(z){try{await api("/api/advert",z?{zero:1}:{});$("#smsg").innerHTML='<span class="good">'+(z?"Zero-hop advert":"Advert")+' sent</span>'}catch(x){alert(x)}}
refresh();setInterval(refresh,3000);setInterval(()=>{if(cur&&!document.hidden)loadMsgs()},1500);
</script></body></html>
"""


SCREEN_PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<link rel="apple-touch-icon" href="/apple-touch-icon.png"><link rel="icon" type="image/png" href="/favicon.png">
<title>MeshTerm</title>
<style>
html{color-scheme:dark}*{scrollbar-width:thin;scrollbar-color:#333 transparent}::-webkit-scrollbar{width:10px;height:10px}::-webkit-scrollbar-track{background:transparent}::-webkit-scrollbar-thumb{background:#333;border-radius:10px}::-webkit-scrollbar-button{display:none}

html,body{margin:0;height:100%;background:#000;overflow:hidden;font:15px system-ui,sans-serif;color:#ece9ff}
#scr{position:absolute;inset:0;margin:auto;max-width:100%;max-height:100%;width:auto;height:auto;
user-select:none;-webkit-user-select:none;touch-action:none;outline:none}
#bar{position:fixed;top:0;right:0;display:flex;gap:6px;padding:6px;opacity:0;transition:opacity .2s}
#bar:hover{opacity:1}#bar a,#bar button{background:#1a1440;border:1px solid #4fe3f0;color:#4fe3f0;border-radius:8px;
padding:4px 10px;text-decoration:none;cursor:pointer;font:inherit}
#msg{position:fixed;inset:0;display:flex;align-items:center;justify-content:center;color:#a79fd6;pointer-events:none}
#login{position:fixed;inset:0;background:#0c0920;display:flex;align-items:center;justify-content:center;z-index:9}
#login form{background:#1a1440;border:1px solid #3a2f7a;border-radius:16px;padding:26px;width:min(92vw,360px)}
#login h2{margin:0 0 4px;color:#4fe3f0;letter-spacing:.08em}#login p{color:#a79fd6}
#login input{width:100%;box-sizing:border-box;background:#0f0b28;border:1px solid #3a2f7a;border-radius:10px;padding:10px 12px;color:#fff;font:inherit}
#login button{width:100%;margin-top:12px;background:#20184a;border:1px solid #46f0a0;color:#46f0a0;border-radius:10px;padding:10px;font:inherit;cursor:pointer}
.err{color:#ff5a7a}.hidden{display:none!important}
#back{position:fixed;left:max(8px,env(safe-area-inset-left));top:max(8px,env(safe-area-inset-top));z-index:5;background:rgba(26,20,64,.85);
border:1px solid #4fe3f0;color:#4fe3f0;border-radius:18px;padding:6px 14px;text-decoration:none;font:600 15px system-ui,sans-serif}
</style></head><body>
<a id="back" href="/#status">&#8249; Back to app</a>
<div id="login" class="hidden"><form onsubmit="return login(event)"><h2>MESHTERM</h2>
<p>Enter the remote access password set on the Pi.</p>
<input type="password" id="pw" autocomplete="current-password" placeholder="Password">
<p id="lerr" class="err"></p><button>Log in</button></form></div>
<div id="msg">Connecting to the Pi's screen…</div>
<img id="scr" tabindex="0" alt="" draggable="false">
<div id="ov" style="position:absolute;left:0;top:0;pointer-events:none;z-index:2"></div>
<div id="bar"><a href="/simple" title="Phone-friendly view">Simple view</a><button onclick="logout()">Log out</button></div>
<script>
const img=document.getElementById("scr");let W=1920,H=1080,q=[],down=false,lastMove=0,boxes=[];
// Phones: the screen is a picture, so real (invisible) text boxes are laid over the Pi's text boxes. Tapping one
// is a normal tap on a text box, so the phone opens its keyboard; what's typed is passed on to the Pi. Two spaces
// sit in each so backspace always has something to delete. While the keyboard is up, the picture slides up so the
// box you're typing in stays in view above the keyboard.
const ov=document.getElementById("ov"),SENT="  ",TOUCH=matchMedia("(pointer:coarse)").matches;let active=null,shiftY=0;
function typed(el){const v=el.value;if(v.startsWith(SENT)){const add=v.slice(SENT.length);
for(const part of add.split(/(\n)/)){if(part=="\n")send({t:"key",key:"Enter"});else if(part)send({t:"text",text:part})}}
else{for(let i=0;i<Math.max(1,SENT.length-v.length);i++)send({t:"key",key:"Backspace"})}
el.value=SENT;try{el.setSelectionRange(SENT.length,SENT.length)}catch(x){}}
function mkBox(){const el=document.createElement("input");el.type="text";
for(const [k,v] of Object.entries({autocomplete:"off",autocorrect:"off",autocapitalize:"off",spellcheck:"false","aria-label":"Type"}))el.setAttribute(k,v);
el.style.cssText="position:absolute;pointer-events:auto;opacity:.02;font-size:16px;background:transparent;border:0;padding:0;margin:0;color:transparent;caret-color:transparent;outline:none";
el.addEventListener("focus",()=>{active=el;const b=el.dataset.b.split(",").map(Number);const x=b[0]+Math.min(b[2]/2,60),y=b[1]+b[3]/2;
send({t:"down",x,y});send({t:"up",x,y});el.value=SENT;setTimeout(fit,350)});
el.addEventListener("blur",()=>{if(active===el){active=null;unfit()}});
el.addEventListener("input",()=>typed(el));return el}
function place(){if(!TOUCH)return;const r=img.getBoundingClientRect(),sx=r.width/W,sy=r.height/H,els=[...ov.children];
Object.assign(ov.style,{left:r.left+"px",top:r.top+"px",width:r.width+"px",height:r.height+"px"});
boxes.forEach((b,i)=>{let el=els[i];if(!el){el=mkBox();ov.appendChild(el)}el.dataset.b=b.join(",");
const h=Math.max(b[3]*sy,36);           // at least a finger's height, even when the picture is small
Object.assign(el.style,{left:b[0]*sx+"px",top:(b[1]+b[3]/2)*sy-h/2+"px",width:b[2]*sx+"px",height:h+"px",display:""})});
for(let i=boxes.length;i<els.length;i++)if(els[i]!==active)els[i].style.display="none"}
function fit(){if(!active)return;const vv=window.visualViewport;if(!vv)return;
const over=active.getBoundingClientRect().bottom-(vv.offsetTop+vv.height-12);
if(Math.abs(over)>2&&(over>0||shiftY>0)){shiftY=Math.max(0,shiftY+over);img.style.transform="translateY("+(-shiftY)+"px)";place()}}
function unfit(){shiftY=0;img.style.transform="";window.scrollTo(0,0);place()}
if(window.visualViewport){visualViewport.addEventListener("resize",()=>{place();fit()});visualViewport.addEventListener("scroll",fit)}
window.addEventListener("resize",place);img.addEventListener("load",place);
async function post(p,b){return fetch(p,{method:"POST",headers:{"Content-Type":"application/json","X-MeshTerm":"1"},body:JSON.stringify(b)})}
async function start(){const r=await fetch("/api/screen");if(r.status==401){document.getElementById("login").classList.remove("hidden");
document.getElementById("pw").focus();return}const j=await r.json();W=j.w||W;H=j.h||H;
if(!running){running=true;loop()}img.focus()}
let running=false,seq=-1,url=null,fails=0;
function status(t){const m=document.getElementById("msg");if(t){m.textContent=t;m.classList.remove("hidden")}else m.classList.add("hidden")}
async function loop(){while(true){try{const ctl=new AbortController();const to=setTimeout(()=>ctl.abort(),15000);
const r=await fetch("/api/frame?after="+seq,{signal:ctl.signal,cache:"no-store"});clearTimeout(to);
if(r.status==401){running=false;document.getElementById("login").classList.remove("hidden");return}
if(!r.ok)throw new Error("HTTP "+r.status);seq=parseInt(r.headers.get("X-Seq")||"0");
boxes=(r.headers.get("X-Inputs")||"").split(";").filter(Boolean).map(s=>s.split(",").map(Number));place();
const b=await r.blob();const u=URL.createObjectURL(b);img.src=u;if(url)URL.revokeObjectURL(url);url=u;fails=0;status("")}
catch(e){fails++;seq=-1;status(fails>1?"Reconnecting to the Pi…":"");await new Promise(r=>setTimeout(r,Math.min(5000,500*fails)))}}}
async function login(e){e.preventDefault();const r=await post("/api/login",{password:document.getElementById("pw").value});
if(r.ok){document.getElementById("login").classList.add("hidden");start()}else{const j=await r.json().catch(()=>({}));
document.getElementById("lerr").textContent=j.error||"Login failed"}return false}
async function logout(){await post("/api/logout",{});location.reload()}
function pos(e){const r=img.getBoundingClientRect();return{x:Math.round((e.clientX-r.left)*W/r.width),y:Math.round((e.clientY-r.top)*H/r.height)}}
function send(ev){q.push(ev);if(!send.t)send.t=setTimeout(flush,16)}
function flush(){send.t=null;if(!q.length)return;const b=q;q=[];post("/api/input",{events:b}).then(r=>{if(r.status==401)location.reload()})}
/* a finger is a tap OR a scroll: wait to see which, so dragging a list or a pop-up scrolls it instead of clicking */
let tch=null;
img.addEventListener("pointerdown",e=>{e.preventDefault();img.focus();img.setPointerCapture(e.pointerId);down=true;
 if(e.pointerType=="touch"){tch={x0:e.clientX,y0:e.clientY,lx:e.clientX,ly:e.clientY,drag:false,p:pos(e)};return}
 send({t:"down",...pos(e)})});
img.addEventListener("pointerup",e=>{e.preventDefault();down=false;
 if(tch){const t=tch;tch=null;if(!t.drag){send({t:"move",...t.p});send({t:"down",...t.p});send({t:"up",...t.p})}return}
 send({t:"up",...pos(e)})});
img.addEventListener("pointercancel",()=>{down=false;tch=null});
img.addEventListener("pointermove",e=>{
 if(tch){if(!tch.drag&&Math.hypot(e.clientX-tch.x0,e.clientY-tch.y0)>10)tch.drag=true;
  if(tch.drag){const n=performance.now();if(n-lastMove<33)return;lastMove=n;const r=img.getBoundingClientRect(),k=W/r.width;
   send({t:"tscroll",x:tch.p.x,y:tch.p.y,dx:Math.round((e.clientX-tch.lx)*k),dy:Math.round((e.clientY-tch.ly)*k)});tch.lx=e.clientX;tch.ly=e.clientY}return}
 const n=performance.now();if(n-lastMove<(down?33:100))return;lastMove=n;send({t:"move",...pos(e)})});
img.addEventListener("wheel",e=>{e.preventDefault();send({t:"move",...pos(e)});send({t:"wheel",dy:e.deltaY})},{passive:false});
img.addEventListener("contextmenu",e=>e.preventDefault());
const SPECIAL=new Set(["Enter","Backspace","Escape","Tab","Delete","ArrowUp","ArrowDown","ArrowLeft","ArrowRight","PageUp","PageDown","Home","End",
"F1","F2","F3","F4","F5","F6","F7","F8","F9","F10","F11","F12"]);
document.addEventListener("keydown",e=>{if(!document.getElementById("login").classList.contains("hidden"))return;
if(e.metaKey)return;
if(SPECIAL.has(e.key)){e.preventDefault();send({t:"key",key:e.key,shift:e.shiftKey,ctrl:e.ctrlKey,alt:e.altKey});return}
if(e.ctrlKey||e.altKey){if(e.key.length==1&&!(e.ctrlKey&&e.key.toLowerCase()=="v")){e.preventDefault();send({t:"key",key:e.key,ctrl:e.ctrlKey,alt:e.altKey,shift:e.shiftKey})}return}
if(e.key.length==1){e.preventDefault();send({t:"text",text:e.key})}});
document.addEventListener("paste",e=>{const t=(e.clipboardData||window.clipboardData).getData("text");if(t){e.preventDefault();send({t:"text",text:t.slice(0,200)})}});
start();
</script></body></html>
"""


# The phone/tablet app: drawn by the browser itself (fast and native-feeling), talking to the JSON API above.
# Adapts from a phone (tabs along the bottom) to a tablet or unfolded phone (side rail, list beside chat).
APP_PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover,interactive-widget=resizes-content">
<meta name="apple-mobile-web-app-capable" content="yes"><meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black-translucent">
<meta name="apple-mobile-web-app-title" content="MeshTerm"><meta name="theme-color" content="#0e0a24">
<link rel="manifest" href="/manifest.json">
<link rel="apple-touch-icon" href="/apple-touch-icon.png"><link rel="icon" type="image/png" href="/favicon.png">
<title>MeshTerm</title>
<style>
:root{--bg:#0e0a24;--bg2:#140f33;--panel:#1a1440;--panel2:#221a52;--line:#30276a;--text:#ece9ff;--dim:#a79fd6;--faint:#6f679f;
--cyan:#4fe3f0;--mag:#ff4fd8;--green:#46f0a0;--amber:#ffc04d;--red:#ff5a7a;--purple:#a98bff;--blue:#6aa5ff;
--appH:100dvh;--appTop:0px;--sat:env(safe-area-inset-top);--sab:env(safe-area-inset-bottom);--sal:env(safe-area-inset-left);--sar:env(safe-area-inset-right);
--tab:58px;font-size:16px;--head:rgba(14,10,36,.92);--navbg:rgba(20,15,51,.96);--out:#3a2a8a;--ink:#0e0a24;--mapbg:#0b0920}
html[data-theme=dark],html[data-theme=night]{--bg:#000;--bg2:#09090c;--panel:#111116;--panel2:#1c1c23;--line:#2a2a33;--text:#dee0e6;--dim:#8e8e98;--faint:#5c5c66;--head:rgba(0,0,0,.9);--navbg:rgba(9,9,12,.96);--out:#3a2868;--ink:#060608;--mapbg:#000}
html[data-theme=night] body>*:not(#nightov){filter:grayscale(1)}
#nightov{display:none;position:fixed;inset:0;background:rgb(235,34,22);mix-blend-mode:multiply;pointer-events:none;z-index:9999}
html[data-theme=night] #nightov{display:block}
html[data-theme=tokyo]{--bg:#1a1b26;--bg2:#16161e;--panel:#24283b;--panel2:#33384d;--line:#40455c;--text:#c0caf5;--dim:#9ba2c9;--faint:#9aa2c9;--cyan:#7dcfff;--mag:#bb9af7;--green:#9ece6a;--amber:#e0af68;--red:#ea87a4;--purple:#aa9ce2;--blue:#7fa5f6;--head:rgba(26,27,38,.92);--navbg:rgba(22,22,30,.96);--out:#3d59a1;--ink:#1a1b26;--mapbg:#1a1b26}
html[data-theme=nord]{--bg:#2e3440;--bg2:#242933;--panel:#3b4252;--panel2:#4c5362;--line:#5a616f;--text:#eceff4;--dim:#c3cad4;--faint:#c5cad3;--cyan:#add0dc;--mag:#d2c4d3;--green:#beceb3;--amber:#ebcb8b;--red:#dac2c9;--purple:#bacadb;--blue:#bfccdb;--head:rgba(46,52,64,.92);--navbg:rgba(36,41,51,.96);--out:#4c648c;--ink:#2e3440;--mapbg:#2e3440}
html[data-theme=gruvbox]{--bg:#282828;--bg2:#1d2021;--panel:#3c3836;--panel2:#4d4842;--line:#5b554c;--text:#ebdbb2;--dim:#c8b899;--faint:#c8b897;--cyan:#b7bea2;--mag:#dcb0a4;--green:#bfbf3b;--amber:#fabd2f;--red:#ebad8a;--purple:#d6b4a1;--blue:#b8bea1;--head:rgba(40,40,40,.92);--navbg:rgba(29,32,33,.96);--out:#6f4254;--ink:#282828;--mapbg:#282828}
html[data-theme=rose]{--bg:#191724;--bg2:#12101c;--panel:#26233a;--panel2:#38354c;--line:#47445b;--text:#e0def4;--dim:#a5a2bd;--faint:#a6a3bd;--cyan:#9ccfd8;--mag:#e886a6;--green:#9ccfbe;--amber:#f6c177;--red:#e886a6;--purple:#c4a7e7;--blue:#7fa8ce;--head:rgba(25,23,36,.92);--navbg:rgba(18,16,28,.96);--out:#563c6e;--ink:#191724;--mapbg:#191724}
html[data-theme=green]{--bg:#020a04;--bg2:#000602;--panel:#06200d;--panel2:#15361d;--line:#214829;--text:#9dffae;--dim:#4fbf68;--faint:#50ad64;--cyan:#33ff66;--mag:#c8ff4a;--green:#33ff66;--amber:#c8ff4a;--red:#ff783c;--purple:#5adc78;--blue:#3cc8a0;--head:rgba(2,10,4,.92);--navbg:rgba(0,6,2,.96);--out:#0e501e;--ink:#020a04;--mapbg:#020a04}
html[data-theme=amber]{--bg:#0f0800;--bg2:#080400;--panel:#241300;--panel2:#392407;--line:#4b320d;--text:#ffc04d;--dim:#b88a2e;--faint:#bb8a30;--cyan:#ffb000;--mag:#ff8a00;--green:#ffd070;--amber:#ff8a00;--red:#ff5a32;--purple:#ffd070;--blue:#e6a03c;--head:rgba(15,8,0,.92);--navbg:rgba(8,4,0,.96);--out:#603400;--ink:#0f0800;--mapbg:#0f0800}
html[data-theme=light]{--bg:#eef0f6;--bg2:#e2e6f0;--panel:#ffffff;--panel2:#e7e7e8;--line:#d4d5d6;--text:#14161f;--dim:#4a4f63;--faint:#606371;--cyan:#016b9e;--mag:#b02078;--green:#0a723a;--amber:#914f04;--red:#b91d30;--purple:#6e32c8;--blue:#1a56ed;--head:rgba(238,240,246,.92);--navbg:rgba(226,230,240,.96);--out:#c8d6ff;--ink:#eef0f6;--mapbg:#eef0f6;color-scheme:light}
html[data-skin=glass]{--gf:rgba(255,255,255,.09);--gb:rgba(255,255,255,.23)}
html[data-skin=glass][data-theme=light]{--gf:rgba(255,255,255,.84);--gb:rgba(255,255,255,.92)}
/* same recipe as the Pi: a vertical wash, three big soft colour glows, faint white panels with a thin white edge, floating rail */
html[data-skin=glass] body{background:radial-gradient(circle 62vh at 12% 15%,color-mix(in srgb,var(--cyan) 34%,transparent),transparent),radial-gradient(circle 64vh at 92% 85%,color-mix(in srgb,var(--mag) 34%,transparent),transparent),radial-gradient(circle 50vh at 78% 5%,color-mix(in srgb,var(--purple) 30%,transparent),transparent),linear-gradient(var(--bg2),var(--bg));background-attachment:fixed}
html[data-skin=glass] #app{background:transparent}
html[data-skin=glass] .tile,html[data-skin=glass] .card,html[data-skin=glass] .setrow,html[data-skin=glass] #setmodal .sheet,html[data-skin=glass] #pmodal .sheet,html[data-skin=glass] .rsheet{background:var(--gf);-webkit-backdrop-filter:blur(10px);backdrop-filter:blur(10px);border:1px solid var(--gb);border-radius:28px;box-shadow:none}
html[data-skin=glass] .tile{border-top:1px solid var(--gb)}
html[data-skin=glass] .head{background:transparent;-webkit-backdrop-filter:none;backdrop-filter:none}
html[data-skin=glass] #nav{background:var(--gf);border:1px solid var(--gb);-webkit-backdrop-filter:blur(10px);backdrop-filter:blur(10px)}
@media (min-width:760px){html[data-skin=glass] #nav{margin:8px 0 8px 8px;border-radius:30px;height:calc(100% - 16px)}}
html[data-skin=glass] #nav button.on{background:color-mix(in srgb,var(--cyan) 27%,transparent);border-radius:24px}
html[data-skin=glass] .row{border-bottom-color:transparent;border-radius:18px;margin:2px 8px}html[data-skin=glass] .row.sel{background:var(--gf)}
html[data-skin=glass] .btn,html[data-skin=glass] .chip{border-radius:999px}
html[data-skin=minimal] .tile,html[data-skin=minimal] .card,html[data-skin=minimal] .setrow,html[data-skin=minimal] #setmodal .sheet,html[data-skin=minimal] #pmodal .sheet,html[data-skin=minimal] .rsheet{background:transparent;border:1px solid var(--line);border-radius:6px;box-shadow:none;-webkit-backdrop-filter:none;backdrop-filter:none}
html[data-skin=minimal] .tile{border-top:1px solid var(--line);padding:10px 12px}
html[data-skin=minimal] .head,html[data-skin=minimal] #nav{background:transparent;-webkit-backdrop-filter:none;backdrop-filter:none}
html[data-skin=minimal] .row{border-bottom-color:var(--line)}html[data-skin=minimal] #home{gap:6px}html[data-skin=minimal] .setrow{margin-bottom:6px}
html{color-scheme:dark;scrollbar-color:var(--line) transparent}
*{scrollbar-width:thin;scrollbar-color:var(--line) transparent}
::-webkit-scrollbar{width:10px;height:10px;background:transparent}
::-webkit-scrollbar-track{background:transparent}
::-webkit-scrollbar-thumb{background:var(--line);border-radius:10px;border:2px solid transparent;background-clip:padding-box}
::-webkit-scrollbar-thumb:hover{background:var(--faint);background-clip:padding-box;border:2px solid transparent}
::-webkit-scrollbar-corner{background:transparent}
::-webkit-scrollbar-button{display:none;width:0;height:0}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html,body{margin:0;height:100%;background:var(--bg);color:var(--text);font:16px/1.35 -apple-system,system-ui,"Segoe UI",Roboto,sans-serif;overflow:hidden}
button{font:inherit;color:inherit;background:none;border:0;cursor:pointer;padding:0}
input,textarea{font:inherit;color:var(--text)}
.hidden{display:none!important}
#app{position:fixed;left:0;right:0;top:var(--appTop);height:var(--appH);display:grid;grid-template-columns:1fr;grid-template-rows:1fr auto;
padding-left:var(--sal);padding-right:var(--sar)}
/* navigation: bottom tabs on narrow screens, side rail on wide ones */
#nav{grid-row:2;display:flex;justify-content:space-around;background:var(--navbg);border-top:1px solid var(--line);
padding-bottom:var(--sab);backdrop-filter:blur(10px);-webkit-backdrop-filter:blur(10px);z-index:5}
#nav button{flex:1;display:flex;flex-direction:column;align-items:center;gap:2px;padding:7px 0 6px;color:var(--faint);font-size:11px;position:relative}
#nav button svg{width:24px;height:24px}
#nav button.on{color:var(--cyan)}
#nav .badge{position:absolute;top:3px;left:calc(50% + 6px)}
.badge{background:var(--mag);color:#fff;border-radius:10px;font-size:11px;font-weight:700;min-width:19px;height:19px;padding:0 5px;display:inline-flex;align-items:center;justify-content:center}
#main{grid-row:1;display:grid;grid-template-columns:1fr;min-height:0;overflow:hidden}
.pane{min-height:0;min-width:0;display:flex;flex-direction:column;overflow:hidden}
#detail{display:none}
body.open #list{display:none} body.open #detail{display:flex} body.open #nav{display:none}
body.full #list{display:none} body.full #detail{display:flex}
@media (min-width:760px){
 #app{grid-template-columns:76px 1fr;grid-template-rows:1fr}
 #nav{grid-row:1;grid-column:1;flex-direction:column;justify-content:flex-start;gap:4px;border-top:0;border-right:1px solid var(--line);
  padding:calc(var(--sat) + 12px) 0 var(--sab)}
 #nav button{flex:0;padding:12px 0}
 #main{grid-column:2;grid-template-columns:minmax(300px,36%) 1fr}
 #main.one{grid-template-columns:1fr}
 body.open #list,body.full #list{display:flex} #detail{display:flex;border-left:1px solid var(--line)}
 body.open #nav{display:flex}
 .back{display:none!important}
 :root{font-size:17px}
}
@media (min-width:1200px){#main{grid-template-columns:400px 1fr}}
/* headers */
.head{display:flex;align-items:center;gap:10px;padding:calc(var(--sat) + 10px) 14px 10px;min-height:56px;background:var(--head);backdrop-filter:blur(12px);-webkit-backdrop-filter:blur(12px);
border-bottom:1px solid var(--line);flex-shrink:0}
@media (min-width:760px){.head{padding-top:14px}}
.head h1{font-size:20px;margin:0;flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;letter-spacing:.01em}
.head .sub{font-size:12px;color:var(--dim);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.head .t{flex:1;min-width:0}.head .t h1{flex:none}
.ib{width:38px;height:38px;border-radius:12px;display:inline-flex;align-items:center;justify-content:center;color:var(--cyan);flex-shrink:0}
.ib:active{background:var(--panel2)} .ib svg{width:22px;height:22px}
.dot{width:9px;height:9px;border-radius:50%;display:inline-block;flex-shrink:0}
.scroll{flex:1;overflow-y:auto;-webkit-overflow-scrolling:touch;overscroll-behavior:contain}
/* chat list */
.row{display:flex;align-items:center;gap:12px;padding:10px 14px;border-bottom:1px solid rgba(48,39,106,.5);cursor:pointer}
.row:active,.row.sel{background:var(--panel)}
.av{width:44px;height:44px;border-radius:50%;flex-shrink:0;display:flex;align-items:center;justify-content:center;font-weight:700;font-size:16px;color:var(--ink)}
.row .mid{flex:1;min-width:0}
.row .top{display:flex;gap:8px;align-items:baseline}
.row .name{font-weight:650;flex:1;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.row .time{font-size:12px;color:var(--faint);flex-shrink:0}
.row .prev{font-size:14px;color:var(--dim);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin-top:2px}
.row .side{display:flex;flex-direction:column;align-items:flex-end;gap:4px}
.sec{padding:14px 14px 6px;font-size:12px;letter-spacing:.12em;color:var(--amber);font-weight:700}
/* conversation */
#msgs{padding:10px 12px 6px;display:flex;flex-direction:column;gap:4px}
.day{align-self:center;font-size:12px;color:var(--faint);background:var(--panel);border-radius:10px;padding:3px 10px;margin:10px 0 4px}
.b{max-width:min(78%,560px);padding:7px 11px 6px;border-radius:16px;background:var(--panel2);align-self:flex-start;word-wrap:break-word;overflow-wrap:anywhere}
.b{border-radius:19px;background:#2c2c2e}html[data-theme=light] .b{background:#e9e9eb}
.b.out{align-self:flex-end;background:#0a84ff!important;color:#fff;border-bottom-right-radius:5px}.b.in{border-bottom-left-radius:5px}
.b.out .meta,.b.out .meta *{color:rgba(255,255,255,.78)!important}.b.out .meta .bad{color:#ffd1d1!important}
.b.out a{color:#fff;text-decoration:underline}
.b .who{font-size:13px;font-weight:700;margin-bottom:1px}
.b .meta{font-size:11px;color:var(--dim);margin-top:2px;text-align:right;white-space:normal;overflow-wrap:anywhere}
#mscroll{overflow-x:hidden}#msgs{min-width:0}.b{min-width:0}
.b .meta .bad{color:var(--red)} .b .meta .ok{color:var(--green)}
#composer{display:flex;align-items:flex-end;gap:8px;padding:8px 10px calc(8px + var(--sab));border-top:1px solid var(--line);background:var(--bg2);flex-shrink:0}
body.kb #composer{padding-bottom:8px}
#txt{flex:1;resize:none;background:var(--panel);border:1px solid var(--line);border-radius:20px;padding:9px 14px;max-height:120px;font-size:16px;outline:none;line-height:1.3}
#txt:focus{border-color:var(--cyan)}
#rcb{height:42px;padding:0 12px;border-radius:21px;border:1px solid var(--green);color:var(--green);background:transparent;font-weight:700;font-size:14px;flex-shrink:0}
.b.rs,.b.rp{cursor:pointer} .warn{color:var(--amber)}
#sendb{width:42px;height:42px;border-radius:50%;background:var(--mag);color:#fff;display:flex;align-items:center;justify-content:center;flex-shrink:0}
#sendb svg{width:21px;height:21px;margin-left:-2px;display:block}
#sendb:disabled{background:var(--panel2);color:var(--dim)}
body.kb #nav{display:none}
/* split/floating iPad-style keyboards don't shrink the page, so we can't tell where they are: type at the top instead */
body.kbtop #detail .head{order:0} body.kbtop #composer{order:1;border-top:0;border-bottom:1px solid var(--line);padding-bottom:8px} body.kbtop #mscroll{order:2;flex:none;height:30vh}
body.kbtop #cnt{bottom:auto;top:calc(100% + 2px)}
#cnt{position:absolute;right:66px;bottom:calc(100% + 2px);font-size:11px;color:var(--faint)}
/* home: the Pi's dashboard, tile for tile */
#home{display:grid;gap:10px;padding:10px;grid-template-columns:1fr 1fr;
 grid-template-areas:"clock clock" "batt sig" "pk pk" "msgs msgs" "nodes traf" "radio sys"}
@media (min-width:760px){#home{grid-template-columns:repeat(4,minmax(0,1fr));grid-auto-rows:minmax(180px,auto);
 grid-template-areas:"clock clock batt sig" "msgs msgs radio nodes" "pk pk traf sys"}}
.tile{background:var(--panel);border:1px solid var(--line);border-top:3px solid var(--ac);border-radius:14px;padding:12px 14px;min-width:0;cursor:pointer;display:flex;flex-direction:column}
.tile:active{background:var(--panel2)}
.th{display:flex;justify-content:space-between;align-items:baseline;gap:8px;margin-bottom:8px}
.th b{color:var(--ac);font-size:12px;letter-spacing:.12em;text-transform:uppercase}.th span{font-size:12px;color:var(--dim);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.bigv{font-size:32px;font-weight:700;color:var(--ac);line-height:1.1;font-variant-numeric:tabular-nums}
.sm{font-size:13px;color:var(--dim)} .tk{display:grid;grid-template-columns:auto 1fr;gap:3px 12px;font-size:14px}.tk>:nth-child(odd){color:var(--faint);font-size:13px}
.tk>:nth-child(even){min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.hbar{height:8px;border-radius:4px;background:var(--bg2);overflow:hidden;margin:6px 0}.hbar i{display:block;height:100%;background:var(--ac)}
#h-clock{display:flex;gap:16px;flex-wrap:wrap;align-items:center;flex:1}
.pills{display:flex;gap:8px;flex-wrap:wrap;align-items:center;padding:2px 2px 10px}.pills .sp{flex:1}
.pill{border-radius:999px;padding:5px 12px;font-size:12px;font-weight:700;letter-spacing:.03em;white-space:nowrap;border:1px solid color-mix(in srgb,var(--pc) 70%,transparent);
color:var(--pc);background:color-mix(in srgb,var(--pc) 18%,transparent);cursor:pointer}.pill.lk{font-size:11px;font-weight:600}
.hid{display:flex;align-items:baseline;gap:10px;flex-wrap:wrap;margin-bottom:4px}.hid b{font-size:17px;letter-spacing:.02em}.hid span{font-size:13px;color:var(--dim)}
#home{padding-top:calc(var(--sat) + 10px)}
@media (min-width:760px){#home{flex:1 0 auto;grid-auto-rows:auto;grid-template-rows:minmax(min-content,.9fr) minmax(min-content,1.1fr) minmax(min-content,1fr);padding-top:10px}}
.clk{font-size:56px;font-weight:700;line-height:1;font-variant-numeric:tabular-nums}.clk small{font-size:24px;color:var(--ac);margin-left:4px}.clk sup{font-size:18px;color:var(--dim);margin-left:4px;vertical-align:top}
.mrow{display:grid;grid-template-columns:auto auto 1fr;gap:8px;font-size:14px;padding:5px 0;border-bottom:1px solid var(--line);align-items:baseline}
.mrow:last-child{border-bottom:0}.mrow .tm{color:var(--faint);font-size:12px}.mrow .cv{color:var(--cyan);max-width:110px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.mrow .tx{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
/* short wide screens (an unfolded phone in Safari): squeeze the dashboard onto one screen */
@media (min-width:760px) and (max-height:640px){#home{gap:8px;padding:8px}.tile{padding:7px 11px;border-radius:12px}
 .th{margin-bottom:3px}.clk{font-size:40px}.clk small{font-size:18px}.clk sup{font-size:14px}.bigv{font-size:24px}
 .tk{font-size:13px;gap:1px 10px}.tk>:nth-child(odd){font-size:12px}.mrow{padding:3px 0;font-size:13px}.sm{font-size:12px}
 .hid b{font-size:15px}.hid span{font-size:12px}#h-clock .tk>:nth-child(n+7){display:none}
 .mrow:nth-child(n+5){display:none}#h-nodes>div:nth-child(n+6){display:none!important}
 #home{flex:1 1 0;min-height:0;grid-template-rows:repeat(3,minmax(0,1fr))}.tile{overflow:hidden}}
/* the Home screen always fits the window: no scrolling */
#home{flex:1 1 0!important;min-height:0;grid-template-rows:repeat(6,minmax(0,1fr))!important;grid-auto-rows:minmax(0,1fr)!important;gap:6px;padding:6px 8px 8px!important}
.scroll:has(#home){overflow:hidden}.tile{overflow:hidden;padding:6px 10px;min-height:0}.th{margin-bottom:3px}.pills{padding-bottom:6px}
@media (min-width:760px){#home{grid-template-rows:repeat(3,minmax(0,1fr))!important}}
@media (max-width:759px){.mrow:nth-child(n+6){display:none}#h-nodes>div:nth-child(n+5){display:none!important}}
/* tile text scales with each tile's own size, so nothing clips or floats in empty space */
.tile{container-type:size;justify-content:space-between;gap:2px}
.tile .th{flex:0 0 auto;margin-bottom:0}.th b{font-size:clamp(10px,5.5cqh,14px)}.th span{font-size:clamp(10px,5.5cqh,13px);min-width:0}
.tile .bigv{font-size:clamp(20px,17cqh,46px)!important}.tile .sm{font-size:clamp(11px,6.4cqh,16px)}
.tile .tk{font-size:clamp(11px,6.6cqh,17px);gap:clamp(1px,2cqh,6px) 10px;align-content:space-evenly;flex:1}.tile .tk>:nth-child(odd){font-size:inherit}
#h-clock .tk{grid-template-columns:auto 1fr auto 1fr;flex:0 0 auto;min-width:0!important;align-content:center}
#h-clock{align-content:space-between;flex:1;min-height:0}.tile .clk{font-size:clamp(30px,26cqh,64px)}.tile .clk small{font-size:.42em}.tile .clk sup{font-size:.32em}
.hid b{font-size:clamp(13px,8cqh,19px)}.hid span{font-size:clamp(10px,5cqh,13px)}
.tile .mrow{font-size:clamp(11px,5.4cqh,16px);padding:clamp(1px,1.4cqh,5px) 0;flex:1;align-items:center}.mrow .tm{font-size:.85em}
#h-nodes>div[style*=space-between]{font-size:clamp(11px,5.6cqh,15px)!important}
.tile .hpk{font-size:clamp(11px,3.4cqh,14px);margin-top:2px;min-height:0;justify-content:flex-start}
.hpr{gap:6px;padding:clamp(2px,1.2cqh,5px) 0;flex:0 0 auto;align-items:center}.hpr .pt{flex:0 0 auto}.hpr .pty{flex:0 1 auto;min-width:0;max-width:34%;overflow:hidden;text-overflow:ellipsis}.hpr .ps{flex:0 0 auto}
.trx .bigv{font-size:clamp(18px,13cqh,38px)!important}.trx{white-space:nowrap}#hsg{flex:1;min-height:20px;height:auto!important}
#home .tile .th b{font-size:13px!important}#home .tile .th span{font-size:12px!important}
.hpr{min-width:0;overflow:hidden}.hpr .pty{max-width:50%}.hpr{gap:5px}.hpr .pt{font-size:.92em}.hpr .ps{margin-left:auto;padding-left:4px;overflow:visible}
.tile .clk{font-size:clamp(34px,34cqh,72px)}.tile .hbar{margin:2px 0}
@media (max-width:759px){.tk{grid-template-columns:1fr;gap:0}.tk>:nth-child(even){white-space:normal;margin-bottom:4px}#h-traf .bigv{font-size:24px}}
/* QR pop-up (kept above the night tint so it stays scannable) */
#modal{position:fixed;inset:0;background:rgba(0,0,0,.65);display:flex;align-items:center;justify-content:center;z-index:10001;padding:16px}
#modal .mbox{background:var(--panel);border:1px solid var(--line);border-radius:20px;padding:16px 18px 18px;width:min(94vw,400px);text-align:center}
#modal .mh{display:flex;align-items:center;gap:8px;text-align:left}#modal .mh b{flex:1;font-size:18px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#smodal{position:fixed;inset:0;background:rgba(0,0,0,.65);display:flex;align-items:flex-end;justify-content:center;z-index:10001}
#smodal .mbox{background:var(--panel);border:1px solid var(--line);border-radius:20px 20px 0 0;padding:14px 16px calc(16px + env(safe-area-inset-bottom));width:min(100vw,560px);max-height:86vh;display:flex;flex-direction:column}
#smodal .mh{display:flex;align-items:center;gap:8px}#smodal .mh b{flex:1;font-size:18px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#sbody{display:flex;flex-direction:column;min-height:0;flex:1;overflow-y:auto;-webkit-overflow-scrolling:touch;overscroll-behavior:contain;padding-bottom:6px}#sbody>*{flex-shrink:0}#sbody #sgrid{flex:0 0 auto;min-height:90px}
#sgrid{display:grid;grid-template-columns:repeat(auto-fill,minmax(118px,1fr));gap:7px;overflow-y:auto;margin-top:10px;padding-bottom:4px;-webkit-overflow-scrolling:touch}
#sgrid button{border:1px solid var(--line);border-radius:12px;padding:10px 6px;font-size:14px;color:var(--text);text-align:center;background:var(--bg2)}
#sgrid button.on{border-color:var(--green);color:var(--green);background:rgba(70,240,160,.1);font-weight:700}
#sgrid button.def{color:var(--purple)}
#qrc{background:#fff;border-radius:12px;margin:10px auto;display:block;width:min(78vw,300px);height:min(78vw,300px)}
/* nodes */
.tools{padding:8px 12px;display:flex;flex-direction:column;gap:8px;border-bottom:1px solid var(--line);flex-shrink:0}
.search{display:flex;align-items:center;gap:8px;background:var(--panel);border:1px solid var(--line);border-radius:12px;padding:0 10px}
.search svg{width:20px;height:20px;color:var(--faint);flex-shrink:0}
.search input{flex:1;background:none;border:0;outline:none;padding:9px 0;font-size:16px}
.chips{display:flex;gap:6px;overflow-x:auto;scrollbar-width:none}.chips::-webkit-scrollbar{display:none}
#nchips{flex-wrap:wrap;overflow:visible;row-gap:6px}
#rmodal{position:fixed;inset:0;background:rgba(0,0,0,.7);display:none;z-index:10002;justify-content:center;align-items:stretch}#rmodal.show{display:flex}
.rsheet{background:var(--bg);width:min(100vw,980px);display:flex;flex-direction:column;height:var(--appH,100dvh);padding-top:var(--sat)}
@media(min-width:1000px){.rsheet{margin:20px 0;height:calc(100dvh - 40px);border:1px solid var(--line);border-radius:22px;overflow:hidden}}
.rhead{display:flex;align-items:center;gap:12px;padding:14px 16px 8px}.ravatar{width:52px;height:52px;border-radius:14px;background:linear-gradient(135deg,#6a5cff,#8a5cf6);display:flex;align-items:center;justify-content:center;font-weight:800;font-size:18px;color:#fff;flex:none}
.rname{font-size:21px;font-weight:800;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.rsub{color:var(--dim);font-size:13px;display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-top:3px}
.rsub .chip{padding:2px 8px;font-size:12px}.rsub .chip.ok{border-color:var(--green);color:var(--green)}
.rtabs{margin:4px 16px 6px}.rstat{display:flex;align-items:center;justify-content:space-between;padding:0 18px 6px;font-size:13px;color:var(--faint)}.rstat .warn{color:var(--amber)}
.btn.sm{padding:5px 12px;font-size:13px}.btn[disabled]{opacity:.4}.btn.big{width:100%;padding:13px;font-size:16px}
.rbody{flex:1;overflow:auto;padding:4px 14px calc(20px + var(--sab));-webkit-overflow-scrolling:touch}
.rcard{background:var(--panel);border:1px solid var(--line);border-radius:18px;padding:14px 16px;margin-bottom:12px}
.rct{font-size:13px;font-weight:700;letter-spacing:.06em;color:var(--dim)}.rbig{font-size:30px;font-weight:800;margin:4px 0 2px;line-height:1.15}.rbig small{font-size:17px;color:var(--dim);font-weight:700}
.rbig.good{color:var(--green)}.rbig.ok{color:var(--amber)}.rbig.bad{color:var(--red)}.rl{color:var(--dim);font-size:14px;margin-top:3px}.rl .warn,b.warn{color:var(--amber)}
.rinfo{display:grid;grid-template-columns:repeat(4,1fr);padding:10px 4px}.ric{text-align:center;padding:4px 6px;border-left:1px solid var(--line);min-width:0}.ric:first-child{border-left:0}
.ril{font-size:12px;color:var(--faint)}.riv{font-weight:700;font-size:14px;margin-top:3px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
@media(max-width:600px){.rinfo{grid-template-columns:1fr 1fr;row-gap:8px}.ric:nth-child(3){border-left:0}}
.rtiles{display:grid;grid-template-columns:repeat(7,1fr);gap:8px;margin-bottom:12px}@media(max-width:700px){.rtiles{grid-template-columns:repeat(4,1fr)}}
.rtile{background:var(--panel);border:1px solid var(--line);border-radius:16px;color:var(--text);font-weight:600;font-size:13px;padding:12px 4px;display:flex;flex-direction:column;align-items:center;gap:6px;min-width:0}
.rtile .rti{color:var(--cyan);font-size:18px;font-weight:800;line-height:1}.rtile.red,.rtile.red .rti{color:var(--red)}.rtile:active{transform:scale(.96)}.rtile[disabled]{opacity:.4}
.rtile.wide{flex-direction:row;justify-content:center;padding:15px 8px;font-size:14px}
.rgrid{display:grid;grid-template-columns:repeat(3,1fr);gap:12px}.rgrid .rcard{margin:0}.rgrid.two{grid-template-columns:1fr 1fr}.rgrid.cmds{gap:10px}
@media(max-width:700px){.rgrid{grid-template-columns:1fr 1fr}.rgrid .rbig{font-size:24px}.rgrid .rbig small{font-size:14px}.rgrid .rl{font-size:13px}.rgrid .rcard{padding:12px}}@media(max-width:380px){.rgrid{grid-template-columns:1fr}}
.c-green .rct{color:var(--green)}.c-amber .rct{color:var(--amber)}.c-cyan .rct{color:var(--cyan)}.c-mag .rct{color:var(--mag)}.c-blue .rct{color:var(--blue)}
.rsec{font-size:18px;font-weight:800;color:var(--dim);margin:18px 4px 10px}
.rlink{display:flex;align-items:center;gap:12px;background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:12px 14px;color:var(--text);text-align:left}.rlink small{color:var(--dim)}.rlink>span:nth-child(2){flex:1}.rlink>span:last-child{color:var(--faint);font-size:22px}
.rli{width:42px;height:42px;border-radius:11px;display:flex;align-items:center;justify-content:center;font-weight:800}.rli.o{background:#f0913a;color:#fff}.rli.g{background:#6b6b75;color:#fff;font-size:14px}
.radj{display:flex;gap:8px;align-items:center;margin-top:10px}.radj .btn{min-width:46px}.rv{min-width:86px;text-align:center;font-weight:700}.rv.pend{color:var(--amber)}
.rgrp{padding:0;overflow:hidden}.rgh{width:100%;display:flex;justify-content:space-between;align-items:center;padding:14px 16px;color:var(--text);text-align:left;font-size:16px}.rgh small{color:var(--dim);font-size:13px}.rgh>span:last-child{color:var(--faint);font-size:22px}
.rgrp.open{border-color:var(--cyan)}.rgs{color:var(--faint);font-size:13px;padding:0 16px 6px}
.rrow{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:10px 16px;border-top:1px solid var(--line)}.rrow .rk{color:var(--faint);font-size:11px;font-family:ui-monospace,monospace}
.rctl{display:flex;justify-content:flex-end;flex:none;max-width:62%}.rctl .radj{margin:0}.rctl .trow input{width:180px}.rna{color:var(--faint);font-size:13px}
.seg.mini button{padding:6px 10px;font-size:13px}
.tog{width:52px;height:30px;border-radius:15px;background:var(--panel2);border:1px solid var(--line);position:relative;transition:.15s}.tog i{position:absolute;top:3px;left:3px;width:22px;height:22px;border-radius:50%;background:#fff;transition:.15s}
.tog.on{background:var(--green);border-color:var(--green)}.tog.on i{left:25px}
.rlogbox{max-height:none;height:calc(var(--appH,100dvh) - 330px);min-height:220px}
.arcbar{display:none}
@media(max-width:700px){.archead{display:none}#composer:has(.arcbar) #sendb{display:none}.arcbar{display:flex;flex-direction:column;align-items:center;justify-content:center;line-height:1.05;height:42px;min-width:50px;padding:0 8px!important;border-radius:14px!important;flex-shrink:0;margin:0!important;font-size:12px!important}.arcbar b{font-size:9px;letter-spacing:.06em}}
.arc{border:1px solid var(--line);color:var(--faint);border-radius:999px;padding:4px 8px;font-size:12px;font-weight:700;white-space:nowrap;margin-right:4px}.arc.on{border-color:var(--green);color:var(--green);background:rgba(70,240,160,.12)}
.rxe{font-size:22px;line-height:1}.rxt{color:var(--dim);font-size:13px}.rxt b{color:var(--text);font-weight:600}
.rq{border-left:3px solid var(--cyan);background:rgba(127,127,160,.12);border-radius:6px;padding:3px 8px;margin:2px 0 4px;font-size:13px;color:var(--dim)}.rq b{color:var(--cyan);font-weight:600;margin-right:4px}
.men{color:var(--cyan);font-weight:600}
#setmodal{position:fixed;inset:0;background:rgba(0,0,0,.65);display:none;align-items:center;justify-content:center;z-index:10001}#setmodal.show{display:flex}
#setmodal .sheet{background:var(--panel);border:1px solid var(--line);border-radius:18px;padding:14px 16px;width:min(96vw,720px);max-height:90vh;display:flex;flex-direction:column;gap:10px}
#setmodal .mh{display:flex;align-items:center}#setmodal .mh h2{flex:1;margin:0;font-size:18px}
.sgrid{display:grid;grid-template-columns:1fr 1fr;gap:10px 14px;overflow:auto}@media(max-width:560px){.sgrid{grid-template-columns:1fr}}
.sf{display:flex;flex-direction:column;gap:4px;font-size:13px;color:var(--dim)}.sf input,.sf select{background:rgba(0,0,0,.25);border:1px solid var(--line);border-radius:10px;color:var(--text);padding:9px 10px;font-size:15px}
.snote{grid-column:1/-1;font-size:12px;color:var(--faint)}
#pmodal{position:fixed;inset:0;background:rgba(0,0,0,.65);display:none;align-items:center;justify-content:center;z-index:10001}#pmodal.show{display:flex}
#pmodal .sheet{background:var(--panel);border:1px solid var(--line);border-radius:18px;padding:14px 16px;width:min(96vw,1100px);max-height:90vh;display:flex;flex-direction:column;gap:8px}
#pmodal .mh{display:flex;align-items:center}#pmodal .mh h2{flex:1;margin:0;font-size:18px}#pmodal .sub{color:var(--dim);font-size:13px}
.ptypes{display:flex;flex-wrap:wrap;gap:6px}.ptab{width:100%;border-collapse:collapse;font-size:13px}.ptab th{position:sticky;top:0;background:var(--panel);text-align:left;color:var(--faint);font-weight:500;padding:4px 6px}
.ptab td{padding:5px 6px;border-top:1px solid var(--line);white-space:nowrap;max-width:320px;overflow:hidden;text-overflow:ellipsis}
.tlog{background:rgba(0,0,0,.25);border:1px solid var(--line);border-radius:12px;padding:8px 10px;margin:10px 0;max-height:260px;min-height:60px;overflow:auto;font-size:13px;font-family:ui-monospace,monospace}
.tl{padding:2px 0;color:var(--dim);white-space:pre-wrap;word-break:break-word}.tl span{color:var(--faint)}.tl.ok{color:var(--green)}.tl.err{color:var(--red)}.tl.cmd{color:var(--cyan,#5cd)}.tl.reply{color:var(--text)}
.trow{display:flex;gap:8px;margin-top:10px}.trow input{flex:1;min-width:0;background:rgba(0,0,0,.25);border:1px solid var(--line);border-radius:10px;color:var(--text);padding:9px 11px;font-size:15px}
.tchk{display:flex;align-items:center;gap:6px;font-size:13px;color:var(--dim);margin-top:6px}
.chip{border:1px solid var(--line);border-radius:16px;padding:4px 11px;font-size:13px;color:var(--dim);white-space:nowrap;flex-shrink:0}
.chip.on{border-color:var(--cyan);color:var(--cyan);background:rgba(79,227,240,.08)}
.star{color:var(--amber);font-size:18px;width:30px;text-align:center}
.star.off{color:var(--faint);opacity:.6}
.kv{display:grid;grid-template-columns:auto 1fr;gap:6px 14px;padding:4px 0}
.kv div:nth-child(odd){color:var(--faint);font-size:14px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:16px;padding:14px 16px;margin:12px}
.card h2{margin:0 0 8px;font-size:13px;letter-spacing:.12em;color:var(--amber)}
.btns{display:flex;flex-wrap:wrap;gap:8px;margin-top:10px}
.btns.even{display:grid;grid-template-columns:repeat(auto-fit,minmax(90px,1fr))}.btns.even .btn{padding:10px 6px;text-align:center}
.btn{transition:transform .08s,opacity .08s}.btn:active{transform:scale(.96);opacity:.85}
.row{transition:background .12s}
@keyframes slin{from{transform:translateX(26px);opacity:0}to{transform:none;opacity:1}}
@media (max-width:759px){body.open #detail{animation:slin .2s ease-out}}
.seg{display:flex;background:var(--bg2);border:1px solid var(--line);border-radius:12px;padding:3px;gap:3px;margin-top:4px}
.seg button{flex:1;padding:8px 4px;border-radius:9px;font-size:14px;color:var(--dim)}.seg button.on{background:var(--panel2);color:var(--cyan);font-weight:650}
.btn{border:1px solid var(--cyan);color:var(--cyan);border-radius:12px;padding:9px 16px;font-weight:600}
.btn.mag{border-color:var(--mag);color:var(--mag)} .btn.solid{background:var(--mag);color:#fff;border-color:var(--mag)}
.cards{display:grid;grid-template-columns:minmax(0,1fr);gap:0}.cards>.card{min-width:0}
@media (min-width:900px){.cards{grid-template-columns:minmax(0,1fr) minmax(0,1fr)}}
.big{font-size:28px;font-weight:700}
.empty{color:var(--faint);text-align:center;padding:40px 20px}
canvas{display:block}
#mapBox{flex:1;position:relative;min-height:0}
#toast{position:fixed;left:50%;transform:translateX(-50%);bottom:calc(var(--tab) + var(--sab) + 14px);background:var(--panel2);border:1px solid var(--line);
border-radius:14px;padding:9px 16px;font-size:14px;z-index:20;max-width:90vw;box-shadow:0 6px 24px rgba(0,0,0,.4)}
.ssel{background:var(--panel2,#1c1c1e);color:var(--text,#fff);border:1px solid var(--line,#444);border-radius:8px;padding:8px 10px;font-size:15px}
#offline{background:var(--amber);color:#1a1200;text-align:center;font-size:13px;padding:3px;font-weight:600}
#login{position:fixed;inset:0;display:flex;align-items:center;justify-content:center;background:var(--bg);z-index:30;padding:20px}
#login form{background:var(--panel);border:1px solid var(--line);border-radius:20px;padding:26px;width:min(92vw,380px)}
#login h2{margin:0 0 4px;color:var(--cyan);letter-spacing:.1em}#login p{color:var(--dim);margin:6px 0 14px}
#login input{width:100%;background:var(--bg2);border:1px solid var(--line);border-radius:12px;padding:12px;font-size:16px;outline:none}
#login button{width:100%;margin-top:12px;background:var(--mag);border-radius:12px;padding:12px;font-weight:700;color:#fff}
.err{color:var(--red)}
.leaflet-container{background:var(--mapbg)!important}
@media (min-width:760px){body.sys #stbox{overflow-y:auto}
body.sys .cards{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));align-items:stretch;align-content:start;gap:0}
body.sys .cards>.card{margin:6px 8px;padding:10px 16px}
body.sys .cards>.card:last-child{grid-column:1/-1}}
@media (min-width:760px){.ngrid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));grid-template-rows:auto auto minmax(0,1fr);align-items:stretch;gap:0 4px;align-content:start;overflow:hidden}
.ngrid>.card{margin:6px 8px;padding:10px 16px;min-height:0;overflow:auto}
.ngrid>.card:nth-child(1){grid-area:1/1/2/3;display:flex;align-items:center;gap:18px}.ngrid>.card:nth-child(1)>div:first-child{flex:0 0 auto}
.ngrid>.card:nth-child(1) .btns{flex:1;flex-wrap:nowrap;margin:0}
.ngrid>.card:nth-child(2){grid-area:2/1/4/2}
.ngrid>.card:nth-child(3){grid-area:2/2/3/3}.ngrid>.card:nth-child(4){grid-area:3/2/4/3}
.ngrid.nomng>.card:nth-child(3){grid-area:2/2/4/3}
.ngrid .btns .btn{padding:8px 8px;font-size:14px;white-space:nowrap}.ngrid .big{font-size:20px!important}.ngrid .kv{font-size:13px}.ngrid .tlog{max-height:none}}
@media (min-width:760px){
body.rad #stbox{overflow:hidden;display:flex;flex-direction:column;min-height:0}
body.rad .cards{display:flex;flex-direction:column;flex:1;min-height:0}
body.rad .cards>.card{margin:8px 12px;padding:12px 16px;flex:0 0 auto}
body.rad .cards>.card:has(#sg){flex:1 1 0;min-height:0;display:flex;flex-direction:column}
body.rad #sg{flex:1;min-height:50px;height:auto!important}
}
.leaflet-tile-pane{filter:invert(1) hue-rotate(180deg) brightness(.95) contrast(1.05) saturate(.6)}
.tile#h-sys .tk{font-size:clamp(10px,3.2cqh,13px);gap:1px 10px;align-content:start;flex:0 0 auto}.tile#h-sys .stk{height:clamp(8px,2.4cqh,12px)}.tile#h-sys .leg{font-size:clamp(10px,3cqh,13px);gap:0 8px}
.kv .cb{font-size:14px}.kv .cbar{height:10px}.kv .cores{gap:5px}
.who{flex:0 0 auto;margin:4px 0}.stk{display:flex;height:clamp(7px,2.2cqh,12px);border-radius:99px;overflow:hidden;background:var(--bg2)}.stk i{display:block;height:100%}
.leg{display:grid;grid-template-columns:1fr auto;gap:1px 8px;font-size:clamp(10px,3.6cqh,13px);margin-top:4px;align-items:center}.leg span{white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.leg span i{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:5px}.leg b{text-align:right}
.cores{display:flex;flex-direction:column;gap:clamp(2px,1cqh,6px);flex:0 0 auto}
.cb{display:grid;grid-template-columns:2.2em 1fr 3em;align-items:center;gap:8px;font-size:clamp(11px,4.4cqh,15px)}
.cb span{color:var(--faint)}.cb b{text-align:right;font-variant-numeric:tabular-nums}
.cbar{height:clamp(6px,2.6cqh,12px);border-radius:99px;background:var(--bg2);overflow:hidden}.cbar i{display:block;height:100%;border-radius:99px}
.mctl{position:absolute;right:10px;top:10px;z-index:600;display:flex;flex-direction:column;gap:8px}
.mctl button{width:44px;height:44px;border-radius:12px;border:1px solid var(--line);background:var(--head);color:var(--text);font-size:22px;line-height:1}
.mleg{position:absolute;left:8px;bottom:26px;z-index:600;display:flex;gap:10px;flex-wrap:wrap;max-width:80%;background:var(--head);border:1px solid var(--line);border-radius:10px;padding:5px 10px;font-size:12px;color:var(--dim)}
.mleg i{display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:5px;vertical-align:-1px}
.mcl{border-radius:50%;background:var(--amber);color:var(--ink);border:2px solid var(--ink);font-weight:700;font-size:13px;text-align:center;box-shadow:0 0 0 3px color-mix(in srgb,var(--amber) 35%,transparent)}

.lbl{background:var(--head)!important;border:1px solid var(--line)!important;color:var(--text)!important;border-radius:8px!important;
box-shadow:none!important;font-size:12px!important;padding:2px 6px!important}
.lbl:before{display:none}
.rcbox{margin-top:14px;padding-top:12px;border-top:1px solid var(--line)}.rcrow{display:flex;gap:10px;align-items:center;margin-top:10px}.rcrow .btn{flex:0 0 46%;font-size:13px}.rcrow .btn.on{border-color:var(--green);color:var(--green)}.rcrow .btn.warn{border-color:var(--amber);color:var(--amber)}
.rch{display:block;color:var(--faint);font-size:12px;line-height:1.35}.rcw{color:#ffc04d;font-size:12px;line-height:1.4;margin-top:12px}#pmodal .sheet{height:92vh;max-height:92vh}#pmodal .mh{gap:8px}#pmodal .btn.on{border-color:var(--amber);color:var(--amber)}
.plist{flex:1;min-height:0;overflow-y:auto;-webkit-overflow-scrolling:touch;overscroll-behavior:contain;border-top:1px solid var(--line)}
.prow{padding:8px 4px;border-bottom:1px solid var(--line);cursor:pointer;font-size:13px}.prow.open{background:rgba(255,255,255,.04)}
.pl1{display:flex;gap:10px;align-items:baseline;flex-wrap:wrap}.pt{color:var(--faint);font-variant-numeric:tabular-nums}.pty{font-weight:600;color:var(--text)}
.pr{font-size:12px;color:var(--faint)}.pr.direct{color:var(--cyan,#5ee7f0)}.ps{margin-left:auto;font-variant-numeric:tabular-nums}.ps.ok{color:var(--green)}.ps.mid{color:#ffc04d}.ps.bad{color:#ff5a7a}
.pl2{color:var(--text);margin-top:2px;overflow-wrap:anywhere}.pl2:empty{display:none}.pl3{color:var(--dim);font-size:12px;margin-top:2px;overflow-wrap:anywhere}
.dim{color:var(--faint)}.pdet{margin-top:8px;display:grid;gap:5px;font-size:12px}.pdet>div{display:grid;grid-template-columns:92px 1fr;gap:8px}.pdet span{color:var(--faint)}.pdet b{font-weight:400;color:var(--text);overflow-wrap:anywhere}
.pdet code,.hop code{font-family:ui-monospace,monospace;font-size:11px;background:rgba(0,0,0,.3);padding:1px 4px;border-radius:4px}.hops{margin-top:4px;line-height:1.9}.hop{white-space:nowrap}code.wrap{word-break:break-all;white-space:normal}
#ptypes .chip{background:transparent;cursor:pointer}#ptypes .chip.on{border-color:var(--cyan,#5ee7f0);color:var(--cyan,#5ee7f0)}#plist .empty{padding:14px;color:var(--faint);text-align:center}#pold{margin:10px auto;display:block}
#pview{flex:1;min-height:0;display:flex;flex-direction:column;gap:8px;padding:0 14px 10px}#pview .sub{color:var(--dim);font-size:13px}#detail .head .btn.on{border-color:var(--amber);color:var(--amber)}
body.pk #list{display:none!important}body.pk #detail{display:flex}
@media (min-width:760px){#pview{padding:0 18px 12px}#plist{display:grid;grid-template-columns:repeat(auto-fill,minmax(440px,1fr));column-gap:22px;align-content:start}
#plist>.empty,#plist>#pold{grid-column:1/-1}#pview #ptypes{flex-wrap:wrap}#pview #pwin{max-width:520px}.prow{font-size:14px}}
.tsw{margin-left:8px;border:1px solid var(--line);background:transparent;color:var(--dim);border-radius:999px;font-size:11px;padding:2px 8px;cursor:pointer;white-space:nowrap}.tsw:hover{color:var(--text)}
.hpk{flex:1;min-height:250px;overflow:hidden;margin-top:6px;font-size:12px;display:flex;flex-direction:column}.hpk .empty{color:var(--faint);margin:auto}
.hpr{display:flex;gap:8px;align-items:baseline;padding:3px 0;border-bottom:1px solid var(--line);white-space:nowrap}.hpr .pty{flex:0 0 auto}.hpw{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;color:var(--dim)}
@media (min-width:760px){.hpk{min-height:120px}}
.setsec{padding:18px 16px 6px;color:var(--faint);font-size:12px;letter-spacing:.1em;text-transform:uppercase}
.setrow{display:flex;align-items:center;gap:12px;margin:0 12px 8px;padding:12px 14px;background:var(--panel);border-radius:14px;cursor:pointer}
.setrow.off{opacity:.45;cursor:default}.setrow .t{flex:1;min-width:0}.setrow .n{font-weight:600}.setrow .s{color:var(--dim);font-size:13px}
.chv{color:var(--cyan);white-space:nowrap}.sw{width:52px;height:30px;border-radius:15px;background:#3a2f7a;position:relative;flex:none;transition:background .15s}
.sw i{position:absolute;top:3px;left:3px;width:24px;height:24px;border-radius:50%;background:#f5f5f5;transition:left .15s}.sw.on{background:var(--green)}.sw.on i{left:25px}
.sbar{display:inline-block;width:60px;height:8px;border-radius:4px;background:var(--line);vertical-align:middle;overflow:hidden}.sbar i{display:block;height:100%}
.oprow{display:flex;gap:8px;align-items:center;padding:6px 0;border-top:1px solid var(--line)}.oprow .n{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#nav{overflow-x:auto}#nav button{flex:1 1 0;min-width:0;font-size:10.5px}#nav button svg{width:22px;height:22px}.pills{gap:6px}.pill{padding:3px 9px;font-size:11px}
/* small phone screens (iPhone Duo cover screen 376x580): scroll the Home tiles instead of clipping them, compact lists, no map seams */
@media (max-width:759px){
 .tools{padding:6px 12px;gap:6px}.search{min-width:0}.search input{padding:7px 0;min-width:0;width:100%}
 #nchips,#nsort{flex-wrap:nowrap;overflow-x:auto;row-gap:0}
 .row{padding:6px 12px;gap:10px}.av{width:36px;height:36px;font-size:14px}.row .prev{font-size:13px;margin-top:0}
}
@media (max-width:759px) and (max-height:700px),(max-height:520px){
 .scroll:has(#home){overflow-y:auto!important}
 #home{flex:0 0 auto!important;grid-template-rows:none!important;grid-auto-rows:auto!important}
 .tile{container-type:normal!important;overflow:visible;justify-content:flex-start;gap:4px;padding:8px 10px}
 .tile .clk{font-size:44px}.tile .bigv{font-size:26px!important}.trx .bigv{font-size:22px!important}
 .tile .tk{font-size:13px;flex:0 0 auto;align-content:start;gap:0}.tile .sm{font-size:12px}
 .tile .mrow{font-size:13px;flex:0 0 auto;padding:4px 0}.tile .hpk{font-size:13px}
 #h-nodes>div[style*=space-between]{font-size:13px!important;flex-wrap:wrap;gap:0 8px}
 #h-clock .tk,#h-batt .tk,#hsg{display:none!important}.tile .hpr{padding:3px 0}.hpr:nth-child(n+5){display:none}
}
.search{min-width:0}.search input{min-width:0;width:100%}
/* phone turned sideways (about 800x380): tabs become a slim rail on the left, header shrinks, pages scroll */
@media (max-height:520px){
 #app{grid-template-columns:58px 1fr!important;grid-template-rows:1fr!important}
 #nav{grid-row:1!important;grid-column:1!important;flex-direction:column;justify-content:flex-start;gap:0;border-top:0;border-right:1px solid var(--line);padding:4px 0;overflow-y:auto;overflow-x:hidden}
 #nav button{flex:0 0 auto;padding:7px 0 5px;font-size:10px}#nav button svg{width:20px;height:20px}
 #main{grid-column:2!important}
 .head{min-height:32px;padding:4px 12px}.head h1,.head .ttl{font-size:17px}
 .pills{padding-bottom:4px}
 .mleg{display:none}
}
@media (min-width:760px) and (max-height:760px){#nchips,#nsort{flex-wrap:nowrap;overflow-x:auto;row-gap:0}.tools{padding:6px 12px;gap:6px}}
</style></head><body>
<div id="nightov"></div>
<div id="login" class="hidden"><form id="lf"><h2>MESHTERM</h2><p>Enter the remote access password set on the Pi.</p>
<input type="password" id="pw" autocomplete="current-password" placeholder="Password"><p id="lerr" class="err"></p><button>Log in</button></form></div>
<div id="app" class="hidden">
 <nav id="nav"></nav>
 <div id="main"><section class="pane" id="list"></section><section class="pane" id="detail"></section></div>
</div>
<div id="toast" class="hidden"></div>
<div id="smodal" class="hidden"><div class="mbox"><div class="mh"><b id="stitle">Message sound</b><button class="ib" id="sclose" style="font-size:26px">×</button></div><div id="sbody"></div></div></div>
<div id="modal" class="hidden"><div class="mbox"><div class="mh"><b id="mtitle"></b><button class="ib" id="mclose" style="font-size:26px">×</button></div><canvas id="qrc"></canvas><div id="mtext" class="sm"></div><div class="btns even" id="mbtns"></div></div></div>
<script>
/* theme: this phone's own choice, or follow the Pi */
function lsGet(k){try{return localStorage.getItem(k)}catch(e){return null}}function lsSet(k,v){try{v==null?localStorage.removeItem(k):localStorage.setItem(k,v)}catch(e){}}
let cssC={};let piTheme=lsGet("mt_pitheme")||"normal";let piSkin=lsGet("mt_piskin")||"classic";
const THEMES=[["normal","Normal"],["dark","Dark"],["night","Night (red)"],["tokyo","Tokyo Night"],["nord","Nord"],["gruvbox","Gruvbox"],["rose","Rose Pine"],["green","Green phosphor"],["amber","Amber terminal"],["light","Sunlight (light)"]];
function applyTheme(){const t=lsGet("mt_theme")||piTheme;const v=THEMES.some(x=>x[0]==t)?t:"normal";const h=document.documentElement;h.dataset.theme=v;h.dataset.skin=["glass","minimal"].includes(piSkin)?piSkin:"classic";cssC={};
 const m=document.querySelector('meta[name=theme-color]');if(m)m.content=getComputedStyle(h).getPropertyValue("--bg").trim()||"#0e0a24"}
applyTheme();
const LAYS={"current":[4,9,[["clock",0,0,2,3],["batt",2,0,1,3],["sig",3,0,1,3],["msgs",0,3,2,3],["radio",2,3,1,3],["nodes",3,3,1,2],["pk",0,6,2,3],["traf",2,6,1,3],["sys",3,5,1,4]]],"modern":[4,3,[["clock",0,0,2,2],["msgs",2,0,2,2],["sig",0,2,1,1],["nodes",1,2,1,1],["radio",2,2,1,1],["sys",3,2,1,1]]],"messages":[4,3,[["clock",0,0,3,1],["sig",3,0,1,1],["msgs",0,1,3,2],["nodes",3,1,1,1],["sys",3,2,1,1]]],"quiet":[5,3,[["clock",0,0,5,1],["msgs",0,1,3,2],["nodes",3,1,2,2]]],"wall":[3,5,[["clock",0,0,3,3],["msgs",0,3,1,2],["nodes",1,3,1,2],["sig",2,3,1,2]]]};let piLay=lsGet("mt_pilay")||"";
const PORT=[2,18,[["clock",0,0,2,3],["batt",0,3,1,3],["sig",1,3,1,3],["msgs",0,6,2,3],["radio",0,9,1,3],["nodes",1,9,1,2],["traf",0,12,1,3],["sys",1,11,1,4],["pk",0,15,2,3]]];
function layName(){if(piLay&&LAYS[piLay])return piLay;return {glass:"modern",minimal:"quiet"}[piSkin]||"current"}
/* same Home layouts as the Pi: each tile gets its cell, tiles the layout leaves out are hidden (wide screens only) */
function homeLayout(){const h=$("#home");if(!h)return;const wideNow=matchMedia("(min-width:760px)").matches,port=wideNow&&innerHeight>innerWidth*1.15,l=port?PORT:(LAYS[layName()]||LAYS.current);
 const all=["clock","batt","sig","msgs","pk","nodes","radio","traf","sys"],have=new Set(l[2].map(t=>t[0]));
 if(!wideNow){h.style.gridTemplateAreas=h.style.gridTemplateColumns=h.style.gridTemplateRows="";h.querySelectorAll(".tile").forEach(t=>t.style.display="");return}
 const g=Array.from({length:l[1]},()=>Array(l[0]).fill("."));l[2].forEach(([n,c,r,w,hh])=>{for(let y=r;y<r+hh;y++)for(let x=c;x<c+w;x++)if(g[y]&&g[y][x]!==undefined)g[y][x]=n});
 h.style.gridTemplateAreas=g.map(r=>'"'+r.join(" ")+'"').join(" ");h.style.gridTemplateColumns=`repeat(${l[0]},minmax(0,1fr))`;h.style.gridTemplateRows=`repeat(${l[1]},minmax(0,1fr))`;
 h.querySelectorAll(".tile").forEach(t=>{const a=t.style.gridArea;t.style.display=have.has(a)?"":"none"})}
addEventListener("resize",()=>homeLayout());
"use strict";
const css=v=>cssC[v]||(cssC[v]=getComputedStyle(document.documentElement).getPropertyValue(v).trim()),$=s=>document.querySelector(s),esc=t=>String(t??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const ICON={qr:'<path d="M4 4h6v6H4zM14 4h6v6h-6zM4 14h6v6H4z" fill="none" stroke="currentColor" stroke-width="2"/><path d="M14 14h2v2h-2zM18 14h2v2h-2zM16 16h2v2h-2zM14 18h2v2h-2zM18 18h2v2h-2zM6.5 6.5h1v1h-1zM16.5 6.5h1v1h-1zM6.5 16.5h1v1h-1z" fill="currentColor"/>',
outpost:'<circle cx="12" cy="15" r="2" fill="currentColor"/><path d="M7 11a7 7 0 0110 0M4 8a11 11 0 0116 0" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>',
search:'<circle cx="10" cy="10" r="6" fill="none" stroke="currentColor" stroke-width="2"/><path d="M15 15l5 5" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>',
settings:'<circle cx="12" cy="12" r="3" fill="none" stroke="currentColor" stroke-width="2"/><path d="M12 3v3M12 18v3M3 12h3M18 12h3M5.6 5.6l2.1 2.1M16.3 16.3l2.1 2.1M18.4 5.6l-2.1 2.1M7.7 16.3l-2.1 2.1" stroke="currentColor" stroke-width="2" stroke-linecap="round"/>',
home:'<path d="M4 11l8-7 8 7v9h-5v-6H9v6H4z" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/>',
chats:'<path d="M4 5h16v11H9l-5 4z" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/>',
nodes:'<circle cx="6" cy="6" r="2.5" fill="currentColor"/><circle cx="18" cy="8" r="2.5" fill="currentColor"/><circle cx="10" cy="18" r="2.5" fill="currentColor"/><path d="M6 6l12 2-8 10z" fill="none" stroke="currentColor" stroke-width="1.6"/>',
packets:'<path d="M9 6h11M9 12h11M9 18h11" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"/><circle cx="4.5" cy="6" r="1.8" fill="currentColor"/><circle cx="4.5" cy="12" r="1.8" fill="currentColor"/><circle cx="4.5" cy="18" r="1.8" fill="currentColor"/>',
map:'<path d="M12 22s7-7.5 7-12.5A7 7 0 005 9.5C5 14.5 12 22 12 22z" fill="none" stroke="currentColor" stroke-width="2"/><circle cx="12" cy="9.5" r="2.5" fill="currentColor"/>',
radio:'<path d="M5 12a7 7 0 017-7M19 12a7 7 0 01-7 7M2 12a10 10 0 0110-10M22 12a10 10 0 01-10 10" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"/><circle cx="12" cy="12" r="2.2" fill="currentColor"/>',
status:'<path d="M3 12h4l3-7 4 14 3-7h4" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/>',
back:'<path d="M15 4l-8 8 8 8" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/>',
send:'<path d="M4 12l16-8-6 16-3-7z" fill="currentColor"/>',
bell:'<path d="M6 16V11a6 6 0 0112 0v5l2 2H4zM10 20h4" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/>',
belloff:'<path d="M6 16V11a6 6 0 0112 0v5l2 2H4zM10 20h4M3 3l18 18" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/>',
edit:'<path d="M4 20h4L19 9l-4-4L4 16z" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/>',
info:'<circle cx="12" cy="12" r="9" fill="none" stroke="currentColor" stroke-width="2"/><path d="M12 11v6M12 7.5v.5" stroke="currentColor" stroke-width="2.4" stroke-linecap="round"/>',
search:'<circle cx="11" cy="11" r="6" fill="none" stroke="currentColor" stroke-width="2"/><path d="M16 16l4 4" stroke="currentColor" stroke-width="2"/>'};
const svg=n=>`<svg viewBox="0 0 24 24">${ICON[n]}</svg>`;
const TYPES={1:["Companion","var(--cyan)","#4fe3f0"],2:["Repeater","var(--amber)","#ffc04d"],3:["Room","var(--purple)","#a98bff"],4:["Sensor","var(--green)","#46f0a0"]};
const tinfo=t=>TYPES[t]||["Node","var(--dim)","#a79fd6"];
const NAMEC=["#4fe3f0","#ff4fd8","#46f0a0","#ffc04d","#a98bff","#6aa5ff","#ff8a5c","#7cf0e0"];
const ncol=n=>NAMEC[[...String(n||"?")].reduce((a,c)=>a+c.charCodeAt(0),0)%NAMEC.length];
const initials=n=>{const w=String(n||"?").replace(/^[@#]/,"").replace(/[^\p{L}\p{N} ]/gu,"").trim().split(/\s+/);return ((w[0]||"?")[0]+((w[1]||"")[0]||"")).toUpperCase()};
const S={tab:"home",open:null,node:null,state:null,nodes:[],me:null,msgs:{},sig:"",nq:"",nf:"all",ns:"heard",info:null,offset:0};
let wide=matchMedia("(min-width:760px)").matches;

async function api(p,body){const o=body?{method:"POST",headers:{"Content-Type":"application/json","X-MeshTerm":"1"},body:JSON.stringify(body)}:{cache:"no-store"};
 const r=await fetch(p,o);if(r.status==401){showLogin();throw new Error("login")}const j=await r.json().catch(()=>({}));if(!r.ok)throw new Error(j.error||("HTTP "+r.status));return j}
function toast(t){const e=$("#toast");e.textContent=t;e.classList.remove("hidden");clearTimeout(toast.t);toast.t=setTimeout(()=>e.classList.add("hidden"),2600)}
function now(){return Date.now()/1000+S.offset}
function ago(ts){if(!ts)return"never";const d=Math.max(0,now()-ts);if(d<60)return"now";if(d<3600)return Math.floor(d/60)+"m";if(d<86400)return Math.floor(d/3600)+"h";if(d<86400*7)return Math.floor(d/86400)+"d";
 return new Date(ts*1000).toLocaleDateString([], {month:"short",day:"numeric"})}
function hm(ts){return new Date(ts*1000).toLocaleTimeString([], {hour:"numeric",minute:"2-digit"})}
function dist(n){const m=S.me;if(!m||!(n.lat||n.lon))return null;const R=6371,r=Math.PI/180,a=Math.sin((n.lat-m.lat)*r/2)**2+Math.cos(m.lat*r)*Math.cos(n.lat*r)*Math.sin((n.lon-m.lon)*r/2)**2;
 const km=2*R*Math.asin(Math.sqrt(a));const y=Math.sin((n.lon-m.lon)*r)*Math.cos(n.lat*r),x=Math.cos(m.lat*r)*Math.sin(n.lat*r)-Math.sin(m.lat*r)*Math.cos(n.lat*r)*Math.cos((n.lon-m.lon)*r);
 return {mi:km*0.621371,brg:(Math.atan2(y,x)/r+360)%360}}
const dtext=n=>{const d=dist(n);if(!d)return"";return(d.mi<10?d.mi.toFixed(1):Math.round(d.mi))+" mi "+["N","NE","E","SE","S","SW","W","NW"][Math.round(d.brg/45)%8]};
const hopsText=h=>h==null||h<0?"flood":h==0?"direct":h+" hop"+(h>1?"s":"");

/* ---------- layout ---------- */
// the rail matches the Pi's left rail (Home, Chat, Nodes, Map, Radio, System); Packets, Search and Settings open from System
const TABS=[["home","Home"],["chats","Chat"],["nodes","Nodes"],["map","Map"],["radio","Radio"],["status","System"]];
const ALLT=[...TABS.map(t=>t[0]),"packets","search","settings"],isSt=()=>S.tab=="status"||S.tab=="radio";
const FULLT=["search","settings"];
function renderNav(){const un=(S.state?.convs||[]).reduce((a,c)=>a+(c.muted?0:c.unread),0);
 $("#nav").innerHTML=TABS.map(([k,l])=>`<button data-tab="${k}" class="${S.tab==k?"on":""}">${svg(k)}<span>${l}</span>${k=="chats"&&un?`<span class="badge">${un}</span>`:""}</button>`).join("")+`<button data-tab="_reload" id="reloadbtn"><svg viewBox="0 0 24 24" width="24" height="24"><path d="M20 12a8 8 0 11-2.6-5.9M20 4v5h-5" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/></svg><span>Refresh</span></button>`}
$("#nav").addEventListener("click",e=>{const b=e.target.closest("button");if(!b)return;if(b.dataset.tab=="_reload"){location.replace(location.pathname+"?r="+Date.now()+location.hash);return}go(b.dataset.tab)});
function layout(){const b=document.body;b.classList.toggle("pk",S.tab=="packets");const full=(!wide&&["home","map","status","radio",...FULLT].includes(S.tab))||S.tab=="packets";
 const detailOnly=wide&&["status","radio","home","map","packets",...FULLT].includes(S.tab);$("#main").classList.toggle("one",detailOnly);if(detailOnly)$("#list").style.display="none";else $("#list").style.display="";
 b.classList.toggle("open",!wide&&!!(S.open&&S.tab=="chats"||S.node&&S.tab=="nodes"));b.classList.toggle("full",full)}
function go(tab){if(tab!="radio")document.body.classList.remove("rad");if(tab!="status")document.body.classList.remove("sys");if(S.tab==tab&&!wide){S.open=null;S.node=null}S.tab=tab;if(wide&&tab=="chats"&&!S.open){const k=lastChat();if(k){openChat(k);return}}history.replaceState(null,"","#"+tab);renderAll();if(["home","nodes","map"].includes(tab))loadNodes()}
function renderAll(){renderNav();layout();renderList();renderDetail()}
function syncWide(){const w=matchMedia("(min-width:760px)").matches;if(w!=wide){wide=w;try{dlog_c("wide="+w+" iw="+innerWidth)}catch(e){}renderAll();return true}return false}
function dlog_c(m){try{api("/api/clog",{m})}catch(e){}}
addEventListener("resize",()=>{if(!syncWide()){layout();if(S.map)S.map.invalidateSize()}});
try{matchMedia("(min-width:760px)").addEventListener("change",syncWide)}catch(e){}
setInterval(syncWide,1500);

/* keep the app exactly in the visible area, above the on-screen keyboard (iPhone) */
let vvH=0,vvT=-1;
function fitVV(){const v=visualViewport;if(!v)return;
 /* iOS pans the whole page to reveal the field; undo that so the app stays put and we shrink it to fit instead */
 if(scrollY||document.scrollingElement.scrollTop)scrollTo(0,0);
 const h=Math.round(v.height),t=Math.max(0,Math.round(v.offsetTop));if(h==vvH&&t==vvT)return;
 const sc=$("#mscroll"),atEnd=sc&&sc.scrollHeight-sc.scrollTop-sc.clientHeight<80;
 vvH=h;vvT=t;const r=document.documentElement.style;r.setProperty("--appH",h+"px");r.setProperty("--appTop",t+"px");
 document.body.classList.toggle("kb",innerHeight-h>120);if(atEnd)sc.scrollTop=sc.scrollHeight}
/* the keyboard slides in over ~0.4s and iOS only reports part of it, so follow it frame by frame for a moment */
function kbWatch(){const end=performance.now()+1600;(function f(){fitVV();if(performance.now()<end)requestAnimationFrame(f)})()}
if(window.visualViewport){visualViewport.addEventListener("resize",kbWatch);visualViewport.addEventListener("scroll",fitVV);fitVV()}

let kbI=0;document.addEventListener("focusin",e=>{if(!e.target.matches("input,textarea"))return;kbWatch();clearInterval(kbI);kbI=setInterval(fitVV,150)});
document.addEventListener("focusout",()=>{clearInterval(kbI);kbWatch()});
document.addEventListener("touchend",e=>{if(e.target.matches&&e.target.matches("input,textarea"))kbWatch()},{passive:true});
addEventListener("scroll",fitVV,{passive:true});

/* ---------- list pane ---------- */
function renderList(){const L=$("#list");if(S.tab=="chats")return chatList(L);if(S.tab=="nodes")return nodeList(L);L.innerHTML=""}
function chatList(L){const st=S.state;if(!st){L.innerHTML=`<div class="head"><h1>Chats</h1></div><div class="empty">Loading…</div>`;return}
 const sec=(t,items)=>items.length?`<div class="sec">${t}</div>`+items.map(c=>{const l=c.last,n=c.label;
  return `<div class="row ${S.open==c.key?"sel":""}" data-k="${esc(c.key)}"><div class="av" style="background:${c.kind=="ch"?"var(--cyan)":ncol(n)}">${c.kind=="ch"?"#":esc(initials(n))}</div>
  <div class="mid"><div class="top"><span class="name">${c.fav?"★ ":""}${esc(n)}${c.muted?" 🔕":""}</span><span class="time">${l?ago(l.ts):""}</span></div>
  <div class="prev">${l?esc((l.dir=="out"?"You: ":c.kind=="ch"&&l.who?l.who+": ":"")+l.text):"<i>No messages yet</i>"}</div></div>
  ${c.unread?`<div class="side"><span class="badge" style="${c.muted?"background:var(--faint)":""}">${c.unread}</span></div>`:""}</div>`}).join(""):"";
 const ch=st.convs.filter(c=>c.kind=="ch"),dm=st.convs.filter(c=>c.kind=="dm"&&(c.fav||c.last||S.open==c.key)).sort((a,b)=>(b.fav-a.fav));
 L.innerHTML=`<div class="head"><div class="t"><h1>${esc(st.node||"MeshTerm")}</h1><div class="sub">${st.connected?"<span style='color:var(--green)'>●</span> connected":"<span style='color:var(--red)'>radio not connected</span>"}${st.status&&!/^connected$/i.test(st.status)&&!(st.connected&&/^connected\b/i.test(st.status))?" · "+esc(st.status):""}</div></div></div>
 <div class="tools" style="padding:8px 12px 4px;display:flex;flex-direction:row;gap:8px;align-items:center"><div class="search" style="flex:1">${svg("search")}<input id="cq" type="search" placeholder="Search chats" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false" value="${esc(S.cqv||"")}"></div><button class="btn" id="cnew" style="white-space:nowrap">+ New</button></div>
 <div class="scroll">${sec("CHANNELS",ch)}${sec("DIRECT",dm)}${!st.convs.length?'<div class="empty">No chats yet</div>':""}</div>`;
 L.querySelectorAll(".row").forEach(r=>r.onclick=()=>openChat(r.dataset.k));
 const q=$("#cq"),flt=()=>{S.cqv=q.value;const t=q.value.trim().toLowerCase();L.querySelectorAll(".row").forEach(r=>r.style.display=!t||r.textContent.toLowerCase().includes(t)?"":"none")};
 if(q){q.oninput=flt;if(q.value)flt()}
 const nb=$("#cnew");if(nb)nb.onclick=()=>{toast("Pick a node, then tap Message");go("nodes")}}
function nodeRows(){let ns=S.nodes.slice();const q=S.nq.trim().toLowerCase();
 if(q)ns=ns.filter(n=>(n.name+" "+n.real+" "+n.key).toLowerCase().includes(q));
 const f=S.nf;if(f=="fav")ns=ns.filter(n=>n.fav);else if(f!="all")ns=ns.filter(n=>String(n.type)==f);
 if(S.ns=="name")ns.sort((a,b)=>a.name.localeCompare(b.name));else if(S.ns=="dist")ns.sort((a,b)=>(dist(a)?.mi??1e9)-(dist(b)?.mi??1e9));else ns.sort((a,b)=>b.heard-a.heard);
 ns.sort((a,b)=>b.fav-a.fav);return ns}
function nodeList(L){const counts={all:S.nodes.length,fav:S.nodes.filter(n=>n.fav).length};for(const n of S.nodes)counts[n.type]=(counts[n.type]||0)+1;
 const chip=(k,l)=>`<button class="chip ${S.nf==k?"on":""}" data-f="${k}">${l} ${counts[k]||0}</button>`;
 const keep=document.activeElement&&document.activeElement.id=="nq";
 if(!L.querySelector("#nq")){L.innerHTML=`<div class="head"><h1>Nodes</h1><span class="sub" id="ncount"></span></div>
 <div class="tools"><div class="search">${svg("search")}<input id="nq" type="search" placeholder="Search name, nickname or key" autocomplete="off" autocorrect="off" autocapitalize="off" spellcheck="false"></div>
 <div class="chips" id="nchips"></div><div class="chips" id="nsort"></div></div><div class="scroll" id="nlist"></div>`;
  const i=$("#nq");i.value=S.nq;i.oninput=()=>{S.nq=i.value;fillNodes()};}
 $("#nchips").innerHTML=chip("all","All")+chip("fav","★")+chip("1","Companions")+chip("2","Repeaters")+chip("3","Rooms")+chip("4","Sensors");
 $("#nsort").innerHTML=[["heard","Last heard"],["name","Name"],["dist","Distance"]].map(([k,l])=>`<button class="chip ${S.ns==k?"on":""}" data-s="${k}">${l}</button>`).join("");
 $("#nchips").onclick=e=>{const b=e.target.closest("[data-f]");if(b){S.nf=b.dataset.f;nodeList(L)}};
 $("#nsort").onclick=e=>{const b=e.target.closest("[data-s]");if(b){S.ns=b.dataset.s;nodeList(L)}};
 fillNodes()}
function fillNodes(){const box=$("#nlist");if(!box)return;const ns=nodeRows();$("#ncount").textContent=ns.length+" of "+S.nodes.length;
 box.innerHTML=ns.slice(0,400).map(n=>{const [tl,tc]=tinfo(n.type),d=dtext(n);
 return `<div class="row ${S.node==n.key?"sel":""}" data-k="${n.key}"><div class="av" style="background:${tc};width:38px;height:38px;font-size:14px">${esc(initials(n.name))}</div>
 <div class="mid"><div class="top"><span class="name">${esc(n.name)}</span><span class="time">${ago(n.heard)}</span></div>
 <div class="prev">${tl} · ${hopsText(n.hops)}${d?" · "+d:""}${n.radio?"":" · stored on Pi"}</div></div>
 <button class="star ${n.fav?"":"off"}" data-fav="${n.key}">${n.fav?"★":"☆"}</button></div>`}).join("")||'<div class="empty">No nodes match</div>';
 box.onclick=e=>{const f=e.target.closest("[data-fav]");if(f){e.stopPropagation();toggleFav(f.dataset.fav);return}const r=e.target.closest(".row");if(r)openNode(r.dataset.k)}}

/* ---------- detail pane ---------- */
function renderDetail(){const D=$("#detail");if(S.tab!="map")hideMap();
 if(S.tab=="chats")return S.open?chatView(D):(D.innerHTML=wide?`<div class="empty" style="margin:auto">Pick a chat</div>`:"");
 if(S.tab=="nodes")return S.node?nodeView(D):(D.innerHTML=wide?`<div class="empty" style="margin:auto">Pick a node</div>`:"");
 if(S.tab=="packets")return packetsView(D);if(S.tab=="home")return homeView(D);if(S.tab=="map")return mapView(D);if(isSt())return statusView(D);if(S.tab=="search")return searchView(D);if(S.tab=="settings")return settingsView(D)}
const backBtn=`<button class="ib back" onclick="closeDetail()">${svg("back")}</button>`;
function closeDetail(){if(S.tab=="chats")S.open=null;else S.node=null;renderAll()}

function lastChat(){const k=lsGet("mt_lastchat");return k&&(S.state?.convs||[]).some(c=>c.key==k)?k:null}
async function openChat(k){S.open=k;lsSet("mt_lastchat",k);S.tab="chats";renderAll();await loadMsgs(k,true);api("/api/read",{key:k}).catch(()=>{})}
async function loadMsgs(k,first){try{const j=await api("/api/msgs?key="+encodeURIComponent(k));S.msgs[k]=j.msgs;if(S.open==k)drawMsgs(first)}catch(e){}}
function conv(){return(S.state?.convs||[]).find(c=>c.key==S.open)}
function chatView(D){const c=conv()||{label:S.open,kind:S.open.startsWith("ch")?"ch":"dm"};
 const dmk=c.kind=="dm"?S.open.slice(3):null;
 D.innerHTML=`<div class="head">${backBtn}<div class="t"><h1 ${dmk?'id="cname" style="cursor:pointer"':""}>${esc(c.label)}</h1><div class="sub" id="csub">${c.kind=="ch"?"channel":"direct message"}</div></div>
 ${dmk?`<button class="arc archead ${c.autorc?"on":""}" title="Auto RC'd: answer every message here with RC'd">⟳ Auto RC'd</button>`:""}<button class="ib" id="mute" title="Sound">${svg(c.muted?"belloff":"bell")}</button>${dmk?`<button class="ib" id="cqr" title="QR code">${svg("qr")}</button><button class="ib" id="cinfo" title="Node details">${svg("info")}</button>`:""}</div>
 <div class="scroll" id="mscroll"><div id="msgs"></div></div>
 <div id="composer" style="position:relative"><span id="cnt"></span><textarea id="txt" rows="1" placeholder="Message ${esc(c.label)}" enterkeyhint="send"></textarea><button id="rcb" title="Send RC'd (received)">RC'd</button><button id="sendb" disabled title="Send" aria-label="Send">${svg("send")}</button>${dmk?`<button class="arc arcbar ${c.autorc?"on":""}" title="Auto RC'd: answer every message here with RC'd"><b>AUTO</b>RC'd</button>`:""}</div>`;
 $("#mute").onclick=()=>openSounds(S.open,c.label);
 document.querySelectorAll(".arc").forEach(x=>x.onclick=async()=>{try{const on=!x.classList.contains("on");const j=await api("/api/autorc",{key:S.open,on});toast(j.msg);
  document.querySelectorAll(".arc").forEach(y=>y.classList.toggle("on",j.on));await refresh()}catch(e){toast(e.message)}});
 if(dmk){$("#cqr").onclick=async()=>{try{const n=await api("/api/node?key="+dmk);showQR(n.name,n.qr,n.qrm,"Scan with the MeshCore app: ⋮ menu › Add Contact › Scan QR Code. Another MeshTerm can use /add with the link.")}catch(e){toast(e.message)}};$("#cinfo").onclick=()=>{S.node=dmk;go("nodes");openNode(dmk)};$("#cname").onclick=()=>rename(dmk,c.label.replace(/^@/,""))}
 const t=$("#txt"),b=$("#sendb"),max=S.state?.max_len||140;
 const upd=()=>{const n=new TextEncoder().encode(t.value.trim()).length,parts=n>max?Math.ceil(n/(max-7)):1;
  $("#cnt").textContent=n>max*4?n+"/"+max*4+" · too long":n>max?n+"/"+max+" · sends as "+parts+" messages":n>max*0.7?n+"/"+max:"";
  $("#cnt").style.color=n>max*4?"var(--red)":n>max?"var(--amber)":"";
  b.disabled=!n||n>max*4;t.style.height="auto";t.style.height=Math.min(120,t.scrollHeight)+"px"};
 t.value=S.draft?.[S.open]||"";t.oninput=()=>{(S.draft||(S.draft={}))[S.open]=t.value;upd()};upd();
 let shiftDown=false;
 t.onkeydown=e=>{shiftDown=e.shiftKey;if(e.key=="Enter"&&!e.shiftKey&&!e.isComposing){e.preventDefault();send()}};
 // iOS Safari: after punctuation the keyboard can still report the Return key as part of a text composition, so the
 // keydown above is skipped. beforeinput still reports a real line break (a composition confirm is a different type).
 t.addEventListener("beforeinput",e=>{if((e.inputType=="insertLineBreak"||e.inputType=="insertParagraph")&&!shiftDown){e.preventDefault();send()}});
 b.onclick=send;
 $("#rcb").onclick=()=>{const k=S.open;const l=[...(S.msgs[k]||[])].reverse().find(m=>m.dir=="in");if(l&&!l.rcd){l.rcd="..";drawMsgs()}toast("RC'd sent");
  api("/api/send",{key:k,text:"RC'd"}).catch(e=>toast(e.message)).finally(()=>setTimeout(()=>loadMsgs(k),400))};
 t.addEventListener("blur",()=>setTimeout(()=>{if(document.activeElement!=t)document.body.classList.remove("kbtop")},100));
 {const sc=$("#mscroll");let y0=null,st0=0,end0=false,hold=false;   // tap or swipe down on the messages: put the keyboard away
  const keep=()=>{for(const d of[0,60,250,500,800])setTimeout(()=>{sc.scrollTop=end0?sc.scrollHeight:st0},d)};
  sc.addEventListener("click",()=>{if(document.activeElement==t){end0=sc.scrollHeight-sc.scrollTop-sc.clientHeight<80;st0=sc.scrollTop;t.blur();keep()}});
  sc.addEventListener("touchstart",e=>{hold=false;y0=document.activeElement==t?e.touches[0].clientY:null;st0=sc.scrollTop;end0=sc.scrollHeight-sc.scrollTop-sc.clientHeight<80},{passive:true});
  sc.addEventListener("touchmove",e=>{if(hold){e.preventDefault();return}   // this swipe only closes the keyboard - no scrolling
   if(y0!=null&&e.touches[0].clientY-y0>30&&document.activeElement==t){hold=true;y0=null;e.preventDefault();t.blur();keep()}},{passive:false});
  sc.addEventListener("touchend",()=>{if(hold)keep();hold=false},{passive:true});}
 t.addEventListener("focus",()=>{const touch=navigator.maxTouchPoints>0||matchMedia("(any-pointer:coarse)").matches;if(touch)setTimeout(()=>{const v=visualViewport;if(document.activeElement==t&&(wide||!v||innerHeight-v.height<120)){document.body.classList.add("kbtop");const s=$("#mscroll");if(s)s.scrollTop=s.scrollHeight}},350);for(const d of[300,700,1200])setTimeout(()=>{const s=$("#mscroll");if(s)s.scrollTop=s.scrollHeight},d)});
 drawMsgs(true);if(wide&&!(navigator.maxTouchPoints>0))setTimeout(()=>t.focus({preventScroll:true}),50)}
function fmtText(t){t=t||"";let r=t.match(/^@\[([^\]]+)\]\s*(\S{1,8})\s+[0-9a-z]{8}$/u);
 if(r&&!/[\p{L}\p{N}]/u.test(r[2]))return `<span class="rxe">${esc(r[2])}</span> <span class="rxt">reacted to <b>${esc(r[1])}</b></span>`;
 r=t.match(/^@\[([^\]]+)\]\s*>([\s\S]*?)\.\.\s*([\s\S]*)$/);
 if(r)return `<div class="rq"><b>${esc(r[1])}</b> ${esc(r[2].trim())}…</div>${esc(r[3])}`;
 return esc(t).replace(/@\[([^\]]+)\]/g,'<b class="men">@$1</b>')}
function stText(st){return st==".."?"sending…":st=="sent"?"✓ sent":st=="ok"?'<span class="ok">✓✓ delivered</span>':st=="?"?'<span class="bad">? not confirmed · tap to resend</span>':st=="FAIL"?'<span class="bad">! not sent · tap to resend</span>':st=="wait"?'<span class="warn">⏳ waiting · resends when they\'re heard</span>':st=="re"?'<span class="ok">✓ they replied · probably received</span>':""}
function drawMsgs(stick){const box=$("#msgs");if(!box)return;const sc=$("#mscroll");const atEnd=stick||sc.scrollHeight-sc.scrollTop-sc.clientHeight<80;
 const ms=S.msgs[S.open]||[],c=conv();let out="",day="";
 for(const m of ms){const d=new Date(m.ts*1000).toLocaleDateString([], {weekday:"long",month:"short",day:"numeric"});if(d!=day){day=d;out+=`<div class="day">${d}</div>`}
  const o=m.dir=="out";const who=!o&&c?.kind=="ch"&&m.who?`<div class="who" style="color:${ncol(m.who)}">${esc(m.who)}</div>`:"";
  const sig=(!o&&(m.snr!=null||m.hops!=null)?` · ${m.hops!=null?hopsText(m.hops)+" · ":""}${m.snr!=null?"SNR "+m.snr:""}${m.route&&m.route.length?" · via "+esc((m.route.length>5?[...m.route.slice(0,2),"…",...m.route.slice(-2)]:m.route).join(" › ")):""}`:"")+(!o&&m.rcd?` · <span class="${m.rcd=="ok"?"ok":""}">${m.rcd=="ok"?"✓✓ RC'd":m.rcd=="FAIL"?"RC'd failed":"✓ RC'd"}</span>`:"");
  const rs=o&&m.id&&((c?.kind=="dm"&&["?","FAIL","wait"].includes(m.st))||(c?.kind=="ch"&&m.st=="FAIL"));
  const rp=!o&&m.who&&(c?.kind=="ch"||(c?.kind=="dm"&&m.who!=c.label))&&!/^@\[[^\]]+\]\s*\S{1,8}\s+[0-9a-z]{8}$/.test(m.text||"");
  out+=`<div class="b ${o?"out":"in"}${rs?" rs":""}${rp?" rp":""}"${rs?` data-id="${m.id}"`:""}${rp?` data-who="${esc(m.who)}" data-ix="${ms.indexOf(m)}"`:""}>${who}<div>${fmtText(m.text)}</div><div class="meta">${hm(m.ts)}${o&&m.auto?" · auto":""}${o&&m.st?" · "+(m.st=="ok"&&m.rc?'<span class="ok">✓✓ RC\'d</span>':stText(m.st)):sig}</div></div>`}
 box.innerHTML=out||`<div class="empty">No messages yet. Say hi!</div>`;if(atEnd)sc.scrollTop=sc.scrollHeight;
 box.querySelectorAll(".b.rs").forEach(b=>b.onclick=async()=>{const m=(S.msgs[S.open]||[]).find(x=>x.id==b.dataset.id);if(m)m.st="..";drawMsgs();
  try{const j=await api("/api/resend",{key:S.open,id:b.dataset.id});toast(j.msg)}catch(e){toast(e.message)}setTimeout(()=>loadMsgs(S.open),1500)})
 box.querySelectorAll(".b.rp").forEach(b=>b.onclick=()=>{if(getSelection().toString())return;const m=(S.msgs[S.open]||[])[+b.dataset.ix];if(!m)return;const t=$("#txt");if(!t)return;
  const rm=/^@\[([^\]]+)\]\s*>(.*?)\.\.\s*([\s\S]*)$/.exec(m.text||"");const body=(rm?rm[3]:(m.text||"")).replace(/@\[([^\]]+)\]/g,"@$1").replace(/\s+/g," ").trim();
  const q=body.slice(0,20).trimEnd();t.value=`@[${b.dataset.who}] `+(q?`>${q}.. `:"");t.dispatchEvent(new Event("input"));t.focus({preventScroll:true});t.setSelectionRange(t.value.length,t.value.length);toast("Replying to "+b.dataset.who)})}
async function send(){const t=$("#txt");const text=t.value.replace(/\s+/g," ").trim();if(!text)return;const k=S.open;
 if(new TextEncoder().encode(text).length>(S.state?.max_len||140)*4){toast("Too long - shorten it a bit");return}
 t.value="";if(S.draft)S.draft[k]="";t.dispatchEvent(new Event("input"));t.focus({preventScroll:true});
 (S.msgs[k]=S.msgs[k]||[]).push({ts:now(),who:"me",text,dir:"out",st:".."});drawMsgs(true);
 try{await api("/api/send",{key:k,text})}catch(e){toast(e.message);const m=S.msgs[k];if(m)m.pop();drawMsgs(true);
  if(!t.value){t.value=text;if(S.draft)S.draft[k]=text;t.dispatchEvent(new Event("input"))}}setTimeout(()=>loadMsgs(k),400)}

async function openNode(k){S.node=k;lsSet("mt_lastnode",k);if(S.tab!="nodes"){S.tab="nodes"}renderAll();loadNodes()}
async function nodeView(D){D.innerHTML=`<div class="head">${backBtn}<h1>Node</h1></div><div class="empty">Loading…</div>`;
 let n;try{n=await api("/api/node?key="+S.node)}catch(e){D.innerHTML=`<div class="head">${backBtn}<h1>Node</h1></div><div class="empty">${esc(e.message)}</div>`;return}
 if(S.tab!="nodes"||S.node!=n.key)return;const [tl,tc]=tinfo(n.type),d=dtext(n);
 D.innerHTML=`<div class="head">${backBtn}<div class="t"><h1>${esc(n.name)}</h1><div class="sub">${tl}${n.nick?" · "+esc(n.real):""}</div></div>
 <button class="star ${n.fav?"":"off"}" id="nfav" style="font-size:24px">${n.fav?"★":"☆"}</button></div><div class="scroll ngrid ${[2,3,4].includes(n.type)?"":"nomng"}">
 <div class="card"><div style="display:flex;gap:14px;align-items:center"><div class="av" style="background:${tc};width:60px;height:60px;font-size:22px">${esc(initials(n.name))}</div>
 <div><div class="big" style="font-size:22px">${esc(n.name)}</div><div style="color:var(--dim)">heard ${ago(n.heard)}${ago(n.heard)=="now"?"":" ago"}</div></div></div>
 <div class="btns even">${[1,3].includes(n.type)?`<button class="btn solid" id="nmsg">Message</button>`:""}<button class="btn mag" id="nren">Rename</button><button class="btn" id="nqr">QR code</button><button class="btn" id="nroute">Reset route</button>${n.lat||n.lon?`<button class="btn" id="nmap">On map</button>`:""}</div></div>
 <div class="card"><h2>DETAILS</h2><div class="kv"><div>Type</div><div>${tl}</div><div>Route</div><div>${esc(n.route)}</div>
 ${d?`<div>Distance</div><div>${d}</div>`:""}${n.lat||n.lon?`<div>Location</div><div>${n.lat.toFixed(5)}, ${n.lon.toFixed(5)}</div>`:""}
 <div>Stored</div><div>${n.radio?"On the radio":"On the Pi (moves to the radio when needed)"}</div>${n.delivery?`<div style="grid-column:1/-1;margin-top:4px;color:var(--text)!important;font-size:13px!important"><span style="color:var(--faint);font-size:14px">Delivery</span><br>${esc(n.delivery)}</div>`:""}</div></div>
 ${[2,3,4].includes(n.type)?`<div class="card rmanage"><h2>MANAGE</h2><button class="btn solid big" id="rdopen">Open ${n.type==3?"room":n.type==4?"sensor":"repeater"} dashboard</button><div class="sm" style="color:var(--dim);margin-top:8px">Log in, see battery, radio, signal and packet stats, change settings and send commands.</div></div>`:""}
 <div class="card"><h2>TOOLS</h2><div class="btns even" id="tbtns"><button class="btn" data-t="ping">Ping</button><button class="btn" data-t="telemetry">Telemetry</button>${[2,3,4].includes(n.type)?`<button class="btn" data-t="trace">Trace</button>`:""}</div>
 <div id="tlog" class="tlog"></div></div></div>`;
 if($("#rdopen"))$("#rdopen").onclick=()=>showRdash(n.key);
 toolInit(n);
 $("#nfav").onclick=()=>toggleFav(n.key);$("#nqr").onclick=()=>showQR(n.name,n.qr,n.qrm,"Scan with the MeshCore app: ⋮ menu › Add Contact › Scan QR Code. Another MeshTerm can use /add with the link.");$("#nren").onclick=()=>rename(n.key,n.nick||n.name);
 if($("#nmsg"))$("#nmsg").onclick=async()=>{try{const j=await api("/api/dm",{key:n.key});await refresh();openChat(j.key)}catch(e){toast(e.message)}};
 $("#nroute").onclick=async()=>{try{const j=await api("/api/noderoute",{key:n.key});toast(j.msg)}catch(e){toast(e.message)}};
 if($("#nmap"))$("#nmap").onclick=()=>{S.focus=n;go("map")}}
let toolTimer=null;
async function toolLoad(k){if(S.tab!="nodes"||S.node!=k){clearInterval(toolTimer);return}const el=$("#tlog");if(!el)return;
 try{const j=await api("/api/toollog?key="+k);const atEnd=el.scrollHeight-el.scrollTop-el.clientHeight<40;
  el.innerHTML=j.lines.length?j.lines.map(l=>`<div class="tl ${l.kind}"><span>${hm(l.ts)}</span> ${esc(l.text)}</div>`).join(""):`<div class="tl">Pick a tool. Replies show up here.${j.server?" Repeaters and rooms usually need a login (blank = guest) before Status, Neighbours and commands work.":""}</div>`;
  if(atEnd)el.scrollTop=el.scrollHeight;const p=$("#tpwd");if(p&&j.saved&&!p.value)p.placeholder="Password saved - leave blank to use it"}catch(e){}}
function toolInit(n){clearInterval(toolTimer);const run=async(tool,arg,extra)=>{try{await api("/api/tool",Object.assign({key:n.key,tool,arg},extra||{}));setTimeout(()=>toolLoad(n.key),300)}catch(e){toast(e.message)}};
 document.querySelectorAll("#tbtns .btn").forEach(b=>b.onclick=()=>run(b.dataset.t));
 if($("#tlogin"))$("#tlogin").onclick=()=>{const p=$("#tpwd");run("login",p.value,{remember:$("#trem").checked});p.value=""};
 if($("#tpwd"))$("#tpwd").onkeydown=e=>{if(e.key=="Enter")$("#tlogin").click()};
 const sendCmd=()=>{const c=$("#tcmd");if(c.value.trim())run("cmd",c.value.trim());c.value=""};
 if($("#tsend")){$("#tsend").onclick=sendCmd;$("#tcmd").onkeydown=e=>{if(e.key=="Enter")sendCmd()}}
 toolLoad(n.key);toolTimer=setInterval(()=>toolLoad(n.key),2000)}
function showPackets(){go("packets")}
let PK=null;
async function packetsView(D){const first=!PK;if(first)PK={list:[],names:{},type:"",win:600,paused:false,open:new Set(),more:false,total:0,busy:false,y:0,j:null};const P=PK;
 D.innerHTML=`<div class="head"><div class="t"><h1>Packets</h1><div class="sub">everything your radio hears · tap one for details</div></div><button class="btn${P.paused?" on":""}" id="ppause">${P.paused?"Resume":"Pause"}</button></div>
 <div id="pview"><div class="seg" id="pwin"><button data-w="600" class="${P.win==600?"on":""}">10 min</button><button data-w="3600" class="${P.win==3600?"on":""}">1 hour</button><button data-w="0" class="${P.win==0?"on":""}">All kept</button></div>
 <div id="pstat" class="sub"></div><div id="ptypes" class="ptypes"></div><div id="plist" class="plist"></div></div>`;
 const L=$("#plist");const live=()=>S.tab=="packets"&&document.body.contains(L);
 const rname=r=>r.includes("FLOOD")?"flood":r.includes("DIRECT")?"direct":(r||"?").toLowerCase();
 const tsec=ts=>new Date(ts*1000).toLocaleTimeString([],{hour:"numeric",minute:"2-digit",second:"2-digit"});
 const sigc=x=>x==null?"":x>=5?"ok":x>=-5?"mid":"bad";
 const hop=(h,n)=>`<span class="hop"><code>${esc(h.toUpperCase())}</code>${n&&n.toUpperCase()!=h.toUpperCase()&&n.toUpperCase()!=h.toUpperCase()+"?"?" "+esc(n):n&&n.endsWith("?")?" <i>several</i>":""}</span>`;
 const summary=p=>p.who?esc(p.who)+(p.type=="ADVERT"&&p.atype?` <span class="dim">(${({1:"companion",2:"repeater",3:"room",4:"sensor"})[p.atype]||"node"})</span>`:"")
   :p.chan||p.text?(p.chan?"#"+esc(p.chan)+": ":"")+esc(p.text||""):p.dst?`to ${esc(p.dst_name||p.dst)}${p.src?" from "+esc(p.src_name||p.src):""}`:"";
 const detail=p=>{const R=[];const add=(k,v)=>{if(v!=null&&v!=="")R.push(`<div><span>${k}</span><b>${v}</b></div>`)};
  add("Received",new Date(p.ts*1000).toLocaleString());add("Type",esc(P.names[p.type]||p.type)+` <span class="dim">${esc(p.type)}${p.ver!=null?" · v"+p.ver:""}</span>`);
  add("Route",rname(p.route)+(p.scope?` · scope ${esc(p.scope)}`:""));add("Signal",[p.snr!=null?"SNR "+p.snr+" dB":"",p.rssi!=null?"RSSI "+p.rssi+" dBm":""].filter(Boolean).join(" · "));
  add("Size",p.len!=null?p.len+" bytes":"");add("Path",p.hops&&p.hops.length?`${p.hops.length} hop${p.hops.length>1?"s":""} · ${p.hsz||1}-byte codes<div class="hops">${p.hops.map((h,i)=>hop(h,p.path[i])).join('<span class="dim"> › </span>')}</div>`:"direct from sender (0 hops)");
  if(p.who)add("From",esc(p.who));if(p.akey)add("Key",`<code class="wrap">${esc(p.akey)}</code>`);
  if(p.lat&&p.lon)add("Location",`${(+p.lat).toFixed(5)}, ${(+p.lon).toFixed(5)}`);if(p.ats)add("Advert time",new Date(p.ats*1000).toLocaleString());
  if(p.dst)add("To",hop(p.dst,p.dst_name));if(p.src)add("From",hop(p.src,p.src_name));
  if(p.chan)add("Channel","#"+esc(p.chan));if(p.text)add("Text",esc(p.text));if(p.sts)add("Sent at",new Date(p.sts*1000).toLocaleString());
  if(p.att!=null&&p.att>0)add("Attempt",p.att+1);if(p.ph)add("Packet hash",`<code>${esc(String(p.ph))}</code>`);
  return `<div class="pdet">${R.join("")}</div>`};
 const row=(p,i)=>{const id=p.ts+":"+(p.ph||i);const o=P.open.has(id);
  return `<div class="prow${o?" open":""}" data-id="${esc(id)}"><div class="pl1"><span class="pt">${tsec(p.ts)}</span><span class="pty">${esc(P.names[p.type]||p.type.toLowerCase())}</span><span class="pr ${rname(p.route)}">${rname(p.route)}</span><span class="ps ${sigc(p.snr)}">${p.snr!=null?p.snr+" dB":""}${p.rssi!=null?` <span class="dim">${p.rssi}</span>`:""}</span></div>
  <div class="pl2">${summary(p)}</div><div class="pl3">${p.hops&&p.hops.length?`<b>${p.hops.length}</b> · `+p.path.map(esc).join(" › "):'<span class="dim">0 hops</span>'}${p.len!=null?` <span class="dim">· ${p.len} B</span>`:""}</div>${o?detail(p):""}</div>`};
 const draw=()=>{const y=L.scrollTop||P.y;L.innerHTML=P.list.length?P.list.map(row).join("")+(P.more?`<button class="btn" id="pold">Load older</button>`:`<div class="empty">${P.total} packet${P.total==1?"":"s"} kept · nothing older</div>`)
   :`<div class="empty">Nothing heard yet${P.type?" of this type":""}</div>`;L.scrollTop=y;P.y=L.scrollTop;
  L.querySelectorAll(".prow").forEach(r=>r.onclick=()=>{const id=r.dataset.id;P.open.has(id)?P.open.delete(id):P.open.add(id);draw()});
  const b=$("#pold");if(b)b.onclick=async e=>{e.stopPropagation();await fetchOld()}};
 const q=x=>"/api/packets?win="+P.win+(P.type?"&type="+P.type:"")+x;
 const stats=j=>{P.j=j;const s=j.stats;P.names=j.names;P.total=j.total;
  $("#pstat").textContent=`${P.win==600?"Last 10 min":P.win==3600?"Last hour":"All kept"}: ${s.count} packets · ${s.per_min}/min · flood ${s.flood} · direct ${s.direct}${s.snr_avg!=null?" · avg SNR "+s.snr_avg+" dB":""}${j.oldest?" · kept since "+new Date(j.oldest*1000).toLocaleString([],{month:"short",day:"numeric",hour:"numeric",minute:"2-digit"}):""}`;
  $("#ptypes").innerHTML=`<button class="chip${P.type?"":" on"}" data-t="">all</button>`+Object.entries(s.by_type).sort((a,b)=>b[1]-a[1]).map(([k,v])=>`<button class="chip${P.type==k?" on":""}" data-t="${esc(k)}">${esc(j.names[k]||k.toLowerCase())} ${v}</button>`).join("");
  $("#ptypes").querySelectorAll("button").forEach(b=>b.onclick=()=>{P.type=b.dataset.t;reload()})};
 const reload=async()=>{try{const j=await api(q("&limit=300"));if(!live())return;stats(j);P.list=j.packets;P.more=j.more;P.y=0;L.scrollTop=0;draw()}catch(e){toast(e.message)}};
 const fetchOld=async()=>{if(P.busy||!P.list.length)return;P.busy=true;try{const j=await api(q("&limit=300&before="+P.list[P.list.length-1].ts));P.list=P.list.concat(j.packets);P.more=j.more;draw()}catch(e){toast(e.message)}P.busy=false};
 const poll=async()=>{if(!live()){clearInterval(P.t);P.t=0;return}if(P.paused||P.busy||document.hidden)return;
  try{const since=P.list.length?P.list[0].ts:0;const j=await api(q("&limit=300&since="+since));stats(j);
   if(j.packets.length){const h0=L.scrollHeight;P.list=j.packets.concat(P.list);if(P.list.length>2000)P.list.length=2000;draw();if(L.scrollTop>4)L.scrollTop+=L.scrollHeight-h0}}catch(e){}};
 $("#ppause").onclick=()=>{P.paused=!P.paused;$("#ppause").textContent=P.paused?"Resume":"Pause";$("#ppause").classList.toggle("on",P.paused)};
 $("#pwin").querySelectorAll("button").forEach(b=>b.onclick=()=>{P.win=+b.dataset.w;$("#pwin").querySelectorAll("button").forEach(x=>x.classList.toggle("on",x==b));reload()});
 L.addEventListener("scroll",()=>{P.y=L.scrollTop;if(P.more&&L.scrollTop+L.clientHeight>L.scrollHeight-200)fetchOld()});
 clearInterval(P.t);if(P.j)stats(P.j);if(first||!P.list.length)await reload();else{draw();poll()}P.t=setInterval(poll,2000)}
async function showSettings(){let el=$("#setmodal");if(!el){el=document.createElement("div");el.id="setmodal";el.className="modal";document.body.appendChild(el)}
 let s;try{s=await api("/api/settings")}catch(e){return toast(e.message)}
 const f=(id,lab,inp)=>`<label class="sf"><span>${lab}</span>${inp}</label>`,sel=(id,v,o)=>`<select id="${id}">${o.map(([k,t])=>`<option value="${k}"${String(k)==String(v)?" selected":""}>${t}</option>`).join("")}</select>`,txt=(id,v,ph)=>`<input id="${id}" value="${esc(v??"")}" placeholder="${ph||""}" autocomplete="off">`;
 el.innerHTML=`<div class="sheet"><div class="mh"><h2>Node settings</h2><button class="btn" id="sclose2">Close</button></div><div class="scroll sgrid">
 ${f("","Node name",txt("x_name",s.name))}${f("","Frequency (MHz)",txt("x_freq",s.freq))}
 ${f("","Bandwidth (kHz)",sel("x_bw",s.bw,[[62.5,"62.5"],[125,"125"],[250,"250"],[500,"500"]]))}${f("","Spreading factor",sel("x_sf",s.sf,[5,6,7,8,9,10,11,12].map(x=>[x,"SF"+x])))}
 ${f("","Coding rate",sel("x_cr",s.cr,[5,6,7,8].map(x=>[x,"4/"+x])))}${f("","TX power (dBm, max "+(s.max_tx_power||30)+")",txt("x_tx",s.tx_power))}
 ${f("","Latitude",txt("x_lat",s.lat?(+s.lat).toFixed(6):"","e.g. 46.211000"))}${f("","Longitude",txt("x_lon",s.lon?(+s.lon).toFixed(6):"","e.g. -119.137000"))}
 ${f("","Location in adverts",sel("x_loc",s.share_loc?1:0,[[1,"Shared"],[0,"Not shared"]]))}${f("","New nodes heard",sel("x_add",s.manual_add?1:0,[[0,"Add automatically"],[1,"I choose"]]))}
 ${f("","Direct-message ACKs",sel("x_ack",s.multi_acks?1:0,[[1,"Double (more reliable)"],[0,"Single"]]))}${f("","Path hash size",sel("x_ph",s.path_hash||2,[[1,"1 byte"],[2,"2 bytes"],[3,"3 bytes"]]))}
 ${f("","Flood scope (region)",txt("x_scope",s.scope,"e.g. #washington - blank = everywhere"))}
 <div class="snote" style="grid-column:1/-1">Radio frequency, bandwidth, SF and coding rate must match everyone else on your mesh.</div>
 <div class="snote" style="grid-column:1/-1;margin-top:6px"><b>Node backup</b> - every node and key, favorites and nicknames. Restoring only adds; nothing is deleted. A backup is also made daily.</div>
 <div class="sf" style="grid-column:1/-1;display:flex;gap:8px;align-items:center;margin:4px 0"><select id="nbsel" style="flex:1"></select><button class="btn" id="nbrest">Restore</button><button class="btn" id="nbnow">Back up now</button></div>
 </div>
 <div class="btns"><button class="btn solid" id="xsave">Save to radio</button><button class="btn" id="xhere">Use this phone's location</button></div></div>`;
 const nbLoad=async()=>{try{const j=await api("/api/nodebackups");$("#nbsel").innerHTML=j.list.length?j.list.map(b=>`<option value="${esc(b.name)}">${new Date(b.saved*1000).toLocaleString([],{month:"short",day:"numeric",hour:"numeric",minute:"2-digit"})} - ${b.nodes} nodes, ${b.favs} fav</option>`).join(""):"<option value=''>No backups yet</option>"}catch(e){}};nbLoad();
 $("#nbnow").onclick=async()=>{try{const j=await api("/api/nodebackup",{});toast(j.msg);nbLoad()}catch(e){toast(e.message)}};
 $("#nbrest").onclick=async()=>{const n=$("#nbsel").value;if(!n)return toast("No backup to restore yet");if(!confirm("Restore this node backup? Nothing is deleted - missing nodes, favorites and nicknames are added back."))return;try{const j=await api("/api/noderestore",{name:n});toast(j.msg);nbLoad()}catch(e){toast(e.message)}};
 el.classList.add("show");const close=()=>el.classList.remove("show");$("#sclose2").onclick=close;el.onclick=e=>{if(e.target==el)close()};
  $("#xhere").onclick=()=>navigator.geolocation?navigator.geolocation.getCurrentPosition(p=>{$("#x_lat").value=p.coords.latitude.toFixed(6);$("#x_lon").value=p.coords.longitude.toFixed(6)},()=>toast("Location not available")):toast("Location not available");
 $("#xsave").onclick=async()=>{const g=id=>$("#"+id).value;const b=$("#xsave");b.disabled=true;b.textContent="Saving…";
  try{const j=await api("/api/settings",{name:g("x_name"),freq:g("x_freq"),bw:g("x_bw"),sf:g("x_sf"),cr:g("x_cr"),tx_power:g("x_tx"),lat:g("x_lat")||0,lon:g("x_lon")||0,share_loc:g("x_loc")=="1",manual_add:g("x_add")=="1",multi_acks:g("x_ack")=="1",path_hash:g("x_ph"),scope:g("x_scope")});toast(j.msg);close()}
  catch(e){toast(e.message)}b.disabled=false;b.textContent="Save to radio"}}
async function sendNote(kind){const t=kind=="report"?"Describe the problem (optional) - a log of the last hour is sent with it":"What would you like MeshTerm to do?";
 const v=prompt(t,"");if(v===null)return;try{const j=await api(kind=="report"?"/api/report":"/api/request",{note:v});toast(j.msg||"Sent")}catch(e){toast(e.message)}}
let RD=null;
async function showRdash(key){let el=$("#rmodal");if(!el){el=document.createElement("div");el.id="rmodal";document.body.appendChild(el)}
 RD={key,tab:"dash",grp:"behavior",edit:{},v:null,t:null,busy:false};
 el.innerHTML=`<div class="rsheet"><div class="rhead"><div class="ravatar" id="rav"></div><div style="flex:1;min-width:0"><div class="rname" id="rname">Loading…</div><div class="rsub" id="rsub"></div></div><button class="btn" id="rclose">Done</button></div>
  <div class="seg rtabs" id="rtabs"><button data-t="dash" class="on">Dashboard</button><button data-t="ctl">Controls</button><button data-t="cli">Console</button></div>
  <div id="rstat" class="rstat"></div><div id="rbody" class="rbody"></div></div>`;
 el.classList.add("show");document.body.style.overflow="hidden";
 const close=()=>{el.classList.remove("show");clearInterval(RD&&RD.t);RD=null;document.body.style.overflow=""};
 $("#rclose").onclick=close;
 $("#rtabs").querySelectorAll("button").forEach(b=>b.onclick=()=>{RD.tab=b.dataset.t;$("#rtabs").querySelectorAll("button").forEach(x=>x.classList.toggle("on",x==b));rdRender(true)});
 api("/api/rdash",{key,op:"open"}).catch(()=>{});
 await rdLoad(true);RD&&(RD.t=setInterval(()=>rdLoad(false),1500))}
async function rdLoad(force){if(!RD)return;try{RD.v=await api("/api/rdash?key="+encodeURIComponent(RD.key));rdRender(force)}catch(e){$("#rbody").innerHTML=`<div class="empty">${esc(e.message)}</div>`}}
function rdPost(o,okmsg){return api("/api/rdash",Object.assign({key:RD.key},o)).then(j=>{if(okmsg)toast(okmsg);setTimeout(()=>rdLoad(false),400);return j}).catch(e=>{toast(e.message)})}
const nf=x=>x==null?"—":Number(x).toLocaleString();
function rdRender(force){const v=RD&&RD.v;if(!v)return;
 $("#rav").textContent=(v.name||"?").replace(/[^\p{L}\p{N}]/gu,"").slice(0,2).toUpperCase()||"R";
 $("#rname").textContent=v.name;
 $("#rsub").innerHTML=`${v.type==3?"Room":v.type==4?"Sensor":"Repeater"} · ${esc(v.route)} <span class="chip">🔑 ${esc(v.pk)}</span> <span class="chip ${v.login?"ok":""}">${v.login?(v.admin?"admin":"guest"):"not logged in"}</span>`;
 const reading=v.busy||v.groups.some(g=>g.state=="reading");
 $("#rstat").innerHTML=`<span class="${reading||v.err?"warn":""}">${reading?"Reading from the node…":v.err?esc(v.err):v.ts?"Updated "+hm(v.ts):"Not read yet"}</span><button class="btn sm" id="rref" ${reading||!v.connected?"disabled":""}>↻ Refresh</button>`;
 $("#rref").onclick=()=>rdPost({op:"refresh"});
 const ae=document.activeElement;
 if(!force&&ae&&$("#rmodal").contains(ae)&&ae.tagName=="INPUT"){rdLog();return}
 const B=$("#rbody");const top=B.scrollTop;
 let h="";
 if(!v.login)h+=`<div class="rcard rlogin"><div class="rct">LOG IN</div><div class="trow"><input id="rpwd" type="password" placeholder="Admin password, blank = guest${v.saved?" (or the saved one)":""}" autocomplete="off"><button class="btn solid" id="rgo">Log in</button></div><label class="tchk"><input type="checkbox" id="rrem" checked> Remember the password on the Pi</label><div class="sm" style="color:var(--faint);margin-top:6px">Admin unlocks settings and commands.</div></div>`;
 h+=RD.tab=="dash"?rdDash(v):RD.tab=="ctl"?rdCtl(v):rdCli(v);
 B.innerHTML=h;B.scrollTop=top;
 if($("#rgo")){const go=()=>{rdPost({op:"login",pwd:$("#rpwd").value,remember:$("#rrem").checked},"Logging in…");$("#rpwd").value=""};$("#rgo").onclick=go;$("#rpwd").onkeydown=e=>{if(e.key=="Enter")go()}}
 B.querySelectorAll("[data-cmd]").forEach(b=>b.onclick=()=>{const c=v.cmds.find(x=>x.id==b.dataset.cmd);if(c&&c.confirm&&!confirm(c.label+" "+v.name+"?"))return;rdPost({op:"cmd",id:b.dataset.cmd},c?c.label+"…":"")});
 B.querySelectorAll("[data-tool]").forEach(b=>b.onclick=()=>{rdPost({op:"tool",tool:b.dataset.tool},b.textContent.trim()+"…");if(b.dataset.tool!="neighbours"){RD.tab="cli";$("#rtabs").querySelectorAll("button").forEach(x=>x.classList.toggle("on",x.dataset.t=="cli"));setTimeout(()=>rdRender(true),200)}});
 B.querySelectorAll("[data-grp]").forEach(b=>b.onclick=()=>{RD.grp=b.dataset.grp;const g=v.groups.find(x=>x.id==RD.grp);if(g&&!["read","reading"].includes(g.state))rdPost({op:"group",id:RD.grp});rdRender(true)});
 B.querySelectorAll("[data-adj]").forEach(b=>b.onclick=()=>{const [k,d,lo,hi]=b.dataset.adj.split("|");const it=rdItem(v,k);let cur=parseFloat(RD.edit[k]??(it?it.value:v.tx)??lo);if(isNaN(cur))cur=+lo;RD.edit[k]=Math.round(Math.min(+hi,Math.max(+lo,cur+ +d))*100)/100;rdRender(true)});
 B.querySelectorAll("[data-set]").forEach(b=>b.onclick=async()=>{const [k,val]=b.dataset.set.split("|");let x=val;if(x=="__edit")x=RD.edit[k];if(x=="__input")x=$("#ri_"+k.replace(/\./g,"_")).value;b.disabled=true;const j=await rdPost({op:"set",k,v:x});if(j&&j.msg)toast(j.msg);delete RD.edit[k];rdRender(true)});
 B.querySelectorAll("input[data-txt]").forEach(i=>i.onkeydown=e=>{if(e.key=="Enter")B.querySelector(`[data-set="${i.dataset.txt}|__input"]`).click()});
 if($("#rcmdin")){const send=()=>{const c=$("#rcmdin");if(c.value.trim())rdPost({op:"cli",cmd:c.value.trim()});c.value=""};$("#rsend").onclick=send;$("#rcmdin").onkeydown=e=>{if(e.key=="Enter")send()};rdLog(true)}}
function rdItem(v,k){for(const g of v.groups)for(const i of g.items)if(i.key==k)return i;return null}
function rdLog(stick){const el=$("#rlog");if(!el||!RD||!RD.v)return;const end=stick||el.scrollHeight-el.scrollTop-el.clientHeight<40;
 el.innerHTML=RD.v.lines.length?RD.v.lines.map(l=>`<div class="tl ${l.kind}"><span>${hm(l.ts)}</span> ${esc(l.text)}</div>`).join(""):`<div class="tl">Type a repeater command below: ver, clock, neighbors, get radio, get tx, set tx 20, advert… Replies show up here.</div>`;if(end)el.scrollTop=el.scrollHeight}
function rdDash(v){const cell=(l,x)=>`<div class="ric"><div class="ril">${l}</div><div class="riv">${x==null||x===""?"—":esc(String(x))}</div></div>`;
 const tile=(lab,ic,attr,cls)=>`<button class="rtile ${cls||""}" ${attr} ${v.connected?"":"disabled"}><span class="rti">${ic}</span>${lab}</button>`;
 const card=(cls,title,big,lines,bigcls)=>`<div class="rcard ${cls}"><div class="rct">${title}</div><div class="rbig ${bigcls||""}">${big==null||big===""?"—":big}</div>${lines.filter(Boolean).map(l=>`<div class="rl">${l}</div>`).join("")}</div>`;
 const sc=v.they_hear==null?"":v.they_hear>=5?"good":v.they_hear>=-5?"ok":"bad";
 return `<div class="rcard rinfo">${cell("Firmware",v.ver)}${cell("Clock",v.clock)}${cell("Voltage",v.bat_v==null?null:v.bat_v.toFixed(2)+" V")}${cell("Uptime",v.uptime)}</div>
 <div class="rtiles">${tile("Advert","((•))",'data-cmd="advert"')}${tile("Zero-hop","•))",'data-cmd="zerohop"')}${tile("Neighbours","⋰⋱",'data-tool="neighbours"')}${tile("Sync clock","🕑",'data-cmd="clock"')}${tile("Ping","))",'data-tool="ping"')}${tile("Trace","⤳",'data-tool="trace"')}${tile("Reboot","⏻",'data-cmd="reboot"',"red")}</div>
 <div class="rgrid">
 ${card("c-green","🔋 BATTERY",v.bat_v==null?null:v.bat_v.toFixed(2)+" V",[v.uptime?"Uptime "+v.uptime:"Refresh after logging in",v.bat_v===0?"This board doesn't report its battery":""])}
 ${card("c-amber","📡 RADIO",v.freq?`${v.freq} <small>MHz</small>`:null,[v.sf?`SF${v.sf} · ${v.bw} kHz · CR${v.cr}`:"",v.tx?`TX power ${v.tx} dBm`:"",v.repeat?(v.repeat=="on"?"Repeating on":"<b class=warn>Repeating OFF</b>")+(v.flood_max?` · max ${v.flood_max} hops`:""):""])}
 ${card("c-cyan","📶 SIGNAL",v.they_hear==null?null:v.they_hear+" dB",[v.they_hear!=null?`They hear you ${v.they_hear>0?"+":""}${v.they_hear} dB`:"",v.you_hear!=null?`You hear them ${v.you_hear>0?"+":""}${v.you_hear} dB`:"",v.rssi!=null?`Last RSSI ${v.rssi} dBm`:"",v.noise!=null?`Noise floor ${v.noise} dBm`:""],sc)}
 ${card("c-mag","⇅ PACKETS",v.rx==null?null:"↓ "+nf(v.rx),[v.txd!=null?"↑ "+nf(v.txd)+" sent":"",v.airtime_min!=null?`Airtime ${Math.floor(v.airtime_min/60)}h ${v.airtime_min%60}m`:"",v.chan_use!=null?`Channel use ${v.chan_use}%`:""])}
 ${card("c-amber","⋰ NEIGHBOURS",v.neighbours,[v.best_nb!=null?`Best ${v.best_nb>0?"+":""}${v.best_nb} dB`:"Tap Neighbours to ask",...(v.nb||[]).slice(0,3).map(n=>`${esc(n.name)} · ${n.snr} dB`)])}
 ${card("c-blue","⧉ DUPLICATES",v.dups==null?null:nf(v.dups),[v.dups!=null?`Direct ${nf(v.dups_direct)} · Flood ${nf(v.dups_flood)}`:"",v.full_evts!=null?`Queue full ${nf(v.full_evts)} times`:"",v.queue!=null?`TX queue ${v.queue}`:""])}
 </div>
 <div class="rsec">Tools</div><div class="rgrid two"><button class="rlink" onclick="RD.tab='ctl';document.querySelector('#rtabs [data-t=ctl]').click()"><span class="rli o">⚙︎</span><span><b>Controls</b><br><small>Power, tuning, commands</small></span><span>›</span></button><button class="rlink" onclick="document.querySelector('#rtabs [data-t=cli]').click()"><span class="rli g">&gt;_</span><span><b>Console</b><br><small>Send any repeater command</small></span><span>›</span></button></div>`}
function rdCtl(v){const tx=RD.edit.tx??v.tx;const mw=tx!=null&&tx!==""?"≈ "+Math.round(Math.pow(10,tx/10))+" mW":"Refresh to read it";
 let h=`<div class="rcard"><div class="rct" style="color:var(--amber)">📡 TX POWER</div><div class="rbig">${tx??"—"} <small>dBm</small></div><div class="rl">${mw}</div>
 <div class="radj"><button class="btn" data-adj="tx|-1|1|30">−</button><button class="btn" data-adj="tx|1|1|30">+</button><button class="btn solid" data-set="tx|__edit" ${RD.edit.tx==null?"disabled":""}>Set</button></div>
 <div class="sm" style="color:var(--faint);margin-top:8px">Applies at once. Boards with an amplifier (Heltec V4 and similar) radiate more than this setting. More power reaches farther but uses more battery and airtime - stay within your region's legal limit.</div></div>
 <div class="rsec">Tuning</div>`;
 for(const g of v.groups){const open=RD.grp==g.id;const nread=g.items.filter(i=>i.value!=null).length;
  const sub=g.state=="reading"?"Reading…":g.state=="failed"?"No answer - log in as admin":g.state=="read"?`${nread} of ${g.items.length} read`:`Tap to read ${g.items.length} settings`;
  h+=`<div class="rcard rgrp ${open?"open":""}"><button class="rgh" data-grp="${g.id}"><span><b>${esc(g.label)}</b><br><small>${sub}</small></span><span>${open?"⌄":"›"}</span></button>`;
  if(open&&g.state=="read")h+=`<div class="rgs">${esc(g.sub)}</div>`+g.items.map(i=>rdRow(v,i)).join("");
  h+=`</div>`}
 h+=`<div class="sm" style="color:var(--faint);margin:4px 4px 0">Each group is read from the node only when you open it.</div><div class="rsec">Commands</div><div class="rgrid two cmds">`+
  v.cmds.filter(c=>!["advert","reboot"].includes(c.id)).map(c=>`<button class="rtile wide ${c.confirm?"red":""}" data-cmd="${c.id}" ${v.connected?"":"disabled"}>${esc(c.label)}</button>`).join("")+`</div><div class="sm" style="color:var(--faint);margin:8px 4px">Everything else is in the Console.</div>`;
 return h}
function rdRow(v,i){const k=i.key,val=i.value,kid=k.replace(/\./g,"_");let ctl;
 if(val==null)ctl=`<span class="rna">not on this firmware</span>`;
 else if(i.kind=="onoff"){const on=["on","1","true"].includes(String(val).toLowerCase());ctl=`<button class="tog ${on?"on":""}" data-set="${k}|${on?"off":"on"}" aria-label="${on?"On":"Off"}"><i></i></button>`}
 else if(i.kind=="choice")ctl=`<div class="seg mini">${i.extra.map(o=>`<button class="${String(val)==o?"on":""}" data-set="${k}|${o}">${esc(o)}</button>`).join("")}</div>`;
 else if(i.kind=="num"){const [lo,hi,st,unit]=i.extra;const pend=RD.edit[k];ctl=`<div class="radj"><button class="btn" data-adj="${k}|-${st}|${lo}|${hi}">−</button><span class="rv ${pend!=null?"pend":""}">${pend??val} ${unit}</span><button class="btn" data-adj="${k}|${st}|${lo}|${hi}">+</button>${pend!=null?`<button class="btn solid" data-set="${k}|__edit">Set</button>`:""}</div>`}
 else ctl=`<div class="trow" style="margin:0"><input id="ri_${kid}" data-txt="${k}" value="${esc(String(val))}" placeholder="(blank)" autocomplete="off"><button class="btn solid" data-set="${k}|__input">Set</button></div>`;
 return `<div class="rrow"><div><div>${esc(i.label)}</div><div class="rk">${esc(k)}</div></div><div class="rctl">${ctl}</div></div>`}
function rdCli(v){return `<div class="rcard"><div id="rlog" class="tlog rlogbox"></div><div class="trow"><input id="rcmdin" placeholder="Command, e.g. ver, get tx, set flood.max 32" autocomplete="off" autocapitalize="off" spellcheck="false"><button class="btn mag" id="rsend">Send</button></div>
 <div class="btns">${["ver","clock","neighbors","get radio","get tx","get repeat","stats-packets"].map(c=>`<button class="btn sm" onclick="document.querySelector('#rcmdin').value='${c}';document.querySelector('#rsend').click()">${c}</button>`).join("")}</div></div>`}
async function toggleFav(k){try{const j=await api("/api/fav",{key:k});toast(j.msg);const n=S.nodes.find(x=>x.key==k);if(n)n.fav=j.fav;renderList();if(S.node==k&&S.tab=="nodes")renderDetail();refresh()}catch(e){toast(e.message)}}
async function rename(k,cur){const v=prompt("Nickname (leave empty to remove)",cur||"");if(v===null)return;
 try{const j=await api("/api/nick",{key:k,nick:v});toast(j.msg);await loadNodes();await refresh();renderAll()}catch(e){toast(e.message)}}

/* home tile: live packets */
async function homePk(){const box=$("#hpk");if(!box||S.tab!="home")return;
 if(!document.hidden)try{const j=await api("/api/packets?win=600&limit=14");const b=$("#hpk");if(!b)return;
  const sub=$("#h-rsub");if(sub)sub.textContent=`${j.stats.per_min}/min`;
  const rn=r=>r.includes("FLOOD")?"flood":r.includes("DIRECT")?"direct":"";
  b.innerHTML=j.packets.length?j.packets.map(p=>`<div class="hpr"><span class="pty">${esc(j.names[p.type]||p.type.toLowerCase())}</span><span class="hpw">${esc(p.who||(p.chan?"#"+p.chan+": ":"")+(p.text||"")||(p.path&&p.path.length?p.path.length+" hops via "+p.path[p.path.length-1]:rn(p.route)))}</span><span class="ps ${p.snr==null?"":p.snr>=5?"ok":p.snr>=-5?"mid":"bad"}">${p.snr==null?"":Math.round(p.snr*10)/10}</span></div>`).join(""):'<div class="empty">Nothing heard in the last 10 minutes</div>';
  const hb=b.getBoundingClientRect().bottom;b.querySelectorAll(".hpr").forEach(r=>{if(r.getBoundingClientRect().bottom>hb+1)r.style.display="none"})}catch(e){}
 clearTimeout(homePk.t);homePk.t=setTimeout(homePk,3000)}

/* ---------- map (OpenStreetMap via Leaflet; needs the phone's own internet) ---------- */
function loadLeaflet(){if(window.L)return Promise.resolve();if(loadLeaflet.p)return loadLeaflet.p;
 loadLeaflet.p=new Promise((ok,bad)=>{const c=document.createElement("link");c.rel="stylesheet";c.href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css";document.head.appendChild(c);
  const s=document.createElement("script");s.src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js";s.onload=ok;s.onerror=()=>{loadLeaflet.p=null;bad()};document.head.appendChild(s)});return loadLeaflet.p}
function hideMap(){if(S.mapEl&&S.mapEl.parentNode)S.mapEl.remove()}
async function mapView(D){D.innerHTML=`<div class="head"><div class="t"><h1>Map</h1><div class="sub" id="msub">${S.nodes.filter(n=>n.lat||n.lon).length} located nodes</div></div></div><div id="mapBox"><div class="empty">Loading map…</div></div>`;
 try{await loadLeaflet()}catch(e){$("#mapBox").innerHTML='<div class="empty">The map needs internet on this phone.</div>';return}
 if(S.tab!="map")return;if(!S.mapEl){S.mapEl=document.createElement("div");S.mapEl.style.cssText="position:absolute;inset:0"}
 $("#mapBox").innerHTML="";$("#mapBox").appendChild(S.mapEl);
 $("#mapBox").insertAdjacentHTML("beforeend",`<div class="mctl"><button id="mzi" aria-label="Zoom in">+</button><button id="mzo" aria-label="Zoom out">−</button>${S.me?'<button id="mme" aria-label="Centre on me">◎</button>':""}</div><div class="mleg">${[1,2,3,4].map(t=>`<span><i style="background:${tinfo(t)[2]}"></i>${tinfo(t)[0]}</span>`).join("")}${S.me?'<span><i style="background:#ff4fd8"></i>You</span>':""}</div>`);
 const mz=(d)=>{if(S.map)S.map.setZoom(S.map.getZoom()+d)};$("#mzi").onclick=()=>mz(1);$("#mzo").onclick=()=>mz(-1);if($("#mme"))$("#mme").onclick=()=>{if(S.me&&S.map)S.map.setView([S.me.lat,S.me.lon],Math.max(S.map.getZoom(),12))};
 if(!S.map){S.map=L.map(S.mapEl,{zoomControl:false,attributionControl:true});
  L.tileLayer("/api/tile/{z}/{x}/{y}.png",{maxZoom:19,attribution:'© OpenStreetMap contributors'}).addTo(S.map);
  S.mlayer=L.layerGroup().addTo(S.map);S.map.on("zoomend",drawMarkers);S.map.on("moveend",()=>{const c=S.map.getCenter();lsSet("mt_mapview",JSON.stringify([c.lat,c.lng,S.map.getZoom()]))})
  const pts=S.nodes.filter(n=>n.lat||n.lon).map(n=>[n.lat,n.lon]);if(S.me)pts.push([S.me.lat,S.me.lon]);
  let sv=null;try{sv=JSON.parse(lsGet("mt_mapview")||"null")}catch(e){}
  if(sv&&sv.length==3&&!S.focus)S.map.setView([sv[0],sv[1]],sv[2]);else if(pts.length)S.map.fitBounds(pts,{padding:[30,30],maxZoom:12});else S.map.setView([39,-98],4)}
 setTimeout(()=>{S.map.invalidateSize();drawMarkers();if(S.focus){S.map.setView([S.focus.lat,S.focus.lon],13);S.focus=null}},60)}
function drawMarkers(){if(!S.map)return;S.mlayer.clearLayers();const z=S.map.getZoom(),R=z>=13?0:38,groups={};
 const single=n=>{const m=L.circleMarker([n.lat,n.lon],{radius:7,color:css("--ink"),weight:2,fillColor:tinfo(n.type)[2],fillOpacity:1}).addTo(S.mlayer);
  if(z>=11)m.bindTooltip(esc(n.name),{permanent:true,direction:"right",offset:[8,0],className:"lbl"});m.on("click",()=>openNode(n.key))};
 for(const n of S.nodes){if(!(n.lat||n.lon))continue;if(!R){single(n);continue}const p=S.map.project([n.lat,n.lon],z),k=Math.floor(p.x/R)+","+Math.floor(p.y/R);(groups[k]=groups[k]||[]).push(n)}
 for(const k in groups){const g=groups[k];if(g.length==1){single(g[0]);continue}
  const lat=g.reduce((a,n)=>a+n.lat,0)/g.length,lon=g.reduce((a,n)=>a+n.lon,0)/g.length,sz=g.length<10?30:g.length<100?36:42;
  const m=L.marker([lat,lon],{icon:L.divIcon({className:"",html:`<div class="mcl" style="width:${sz}px;height:${sz}px;line-height:${sz-4}px">${g.length}</div>`,iconSize:[sz,sz]})}).addTo(S.mlayer);
  m.on("click",()=>S.map.fitBounds(g.map(n=>[n.lat,n.lon]),{padding:[50,50],maxZoom:14}))}
 if(S.me)L.circleMarker([S.me.lat,S.me.lon],{radius:9,color:"#ff4fd8",weight:3,fillColor:"#ff4fd8",fillOpacity:.35}).addTo(S.mlayer)}

/* ---------- status ---------- */
/* ---------- Settings / Outpost / Search (same switches and views as the Pi) ---------- */
function drawSettings(rows){$("#setbox").innerHTML=rows.map(r=>r.sec?`<div class="setsec">${esc(r.sec)}</div>`:`<div class="setrow${r.ok?"":" off"}" data-id="${r.id}"><div class="t"><div class="n">${esc(r.label)}</div><div class="s">${esc(r.desc)}${r.link?` <a href="${esc(r.link)}" target="_blank" rel="noopener" onclick="event.stopPropagation()">Open the flasher</a>`:""}</div></div>${r.kind=="tog"?`<span class="sw${r.value?" on":""}"><i></i></span>`:r.kind=="sel"?`<select class="ssel" data-id="${r.id}">${["off","1","2","5","10","15","30","60"].map(o=>`<option value="${o}"${o==r.value?" selected":""}>${o=="off"?"Off":o+" min"}</option>`).join("")}</select>`:`<span class="chv">${esc(r.value)} ›</span>`}</div>`).join("");
 document.querySelectorAll(".setrow").forEach(el=>el.onclick=async(ev)=>{if(el.classList.contains("off")||ev.target.closest("select"))return;try{const id=el.dataset.id;if(id=="theme"||id=="look"||id=="skin")lsSet("mt_theme",null);const j=await api("/api/settings2",{id});drawSettings(j.rows);if(j.msg)toast(j.msg);if(id=="theme"||id=="look"||id=="skin"||id=="layout")refresh().catch(()=>{})}catch(e){toast(e.message)}});
 document.querySelectorAll(".ssel").forEach(sel=>sel.onchange=async()=>{try{const j=await api("/api/settings2",{id:sel.dataset.id,value:sel.value});drawSettings(j.rows);toast("Screen sleep "+(sel.value=="off"?"off":"after "+sel.value+" min"))}catch(e){toast(e.message)}})}
async function settingsView(D){if(!$("#setbox"))D.innerHTML=`<div class="head"><div class="t"><h1>Settings</h1><div class="sub">The same switches as the Pi's Settings tab</div></div></div><div class="scroll" id="setbox"><div class="empty">Loading…</div></div>`;
 let j;try{j=await api("/api/settings2")}catch(e){return}if(S.tab!="settings")return;drawSettings(j.rows)}
async function searchView(D){D.innerHTML=`<div class="head"><div class="t"><h1>Search</h1><div class="sub">Every chat. Add user:name or channel:name to narrow it.</div></div></div><div style="padding:10px 14px"><input id="fq" placeholder="Search messages…" autocomplete="off" style="width:100%"></div><div class="scroll" id="fbox"></div>`;
 let t=null;$("#fq").oninput=()=>{clearTimeout(t);t=setTimeout(async()=>{const q=$("#fq").value.trim();if(!q){$("#fbox").innerHTML="";return}
  try{const j=await api("/api/find?q="+encodeURIComponent(q));$("#fbox").innerHTML=j.res.length?j.res.map(r=>`<div class="row"><div class="t"><div class="s">${esc(r.chat)} · ${esc(r.out?"you":r.who)} · ${new Date(r.ts*1000).toLocaleString([],{month:"short",day:"numeric",hour:"numeric",minute:"2-digit"})}</div><div>${esc(r.text)}</div></div></div>`).join(""):`<div class="empty">No messages match.</div>`}catch(e){toast(e.message)}},300)};$("#fq").focus()}
let opTimer=null;
async function opLoad(){if(S.tab!="outpost"){clearInterval(opTimer);opTimer=null;return}let j;try{j=await api("/api/outpost")}catch(e){return}if(S.tab!="outpost"||!$("#opbox"))return;
 const ago=s=>s<10?"now":s<60?s+"s":s<3600?Math.floor(s/60)+"m":s<86400?Math.floor(s/3600)+"h":Math.floor(s/86400)+"d";
 const st=j.stats,f=(v,u)=>v==null?"-":(v>0?"+":"")+v.toFixed(1)+(u||"");
 const bar=v=>{if(v==null)return"";const p=Math.max(0,Math.min(1,(v+20)/30));return`<span class="sbar"><i style="width:${p*100}%;background:${v>=0?"var(--green)":v>=-10?"var(--amber)":"var(--red)"}"></i></span> ${v>0?"+":""}${Math.round(v)}`};
 $("#opbox").innerHTML=`<div class="cards">
 <div class="card"><h2>LISTENING</h2><div class="kv"><div>Heard 1 h</div><div>${st.h1}</div><div>Heard 24 h</div><div>${st.h24}</div><div>Packets / min</div><div>${st.per_min}</div><div>Best SNR</div><div>${f(st.best)}</div><div>Weakest SNR</div><div>${f(st.worst)}</div></div>
 <div class="s" style="margin-top:8px;color:var(--dim)">${esc(j.radio||"waiting for the radio's statistics…")}</div>
 <div class="btns even" style="margin-top:10px"><button class="btn${j.mode?" solid":""}" id="opmode">Outpost mode: ${j.mode?"ON, no TX":"off"}</button><button class="btn" id="opcov"${j.mode?" disabled title=\"Turn Outpost mode off first\"":""}>Coverage ping${j.mode?" (needs TX)":""}</button></div>
 <div class="s" style="color:var(--faint);margin-top:6px">${j.cov?`Last ping ${ago(j.cov.ago)} ago: ${j.cov.n} answered`:"Asks repeaters to answer; logged with your location"}</div></div>
 <div class="card"><h2>BUSIEST RELAYS (1 H)</h2>${j.relays.length?j.relays.map(r=>`<div class="kv"><div>${esc(r.h)} ${esc(r.name)}</div><div>${r.n}</div></div>`).join(""):`<div class="empty">No relayed packets yet.</div>`}</div>
 <div class="card"><h2>HEARD ON THE AIR</h2>${j.rows.length?j.rows.map(r=>`<div class="oprow"><span class="n">${esc(r.name)}</span><span class="s">${esc(r.type)} · ${ago(r.ago)} · ${r.hops?r.hops+" hop"+(r.hops>1?"s":""):"direct"}</span><span>${bar(r.snr)}</span></div>`).join(""):`<div class="empty">Nothing heard yet.</div>`}</div>
 <div class="card"><h2>LIVE FEED</h2>${j.feed.map(l=>`<div class="s" style="font-family:monospace;font-size:12px">${esc(l)}</div>`).join("")}</div></div>`;
 $("#opmode").onclick=async()=>{try{await api("/api/outpost",{op:"mode"});opLoad()}catch(e){toast(e.message)}};
 $("#opcov").onclick=async()=>{try{await api("/api/outpost",{op:"coverage"});toast("Coverage ping sent")}catch(e){toast(e.message)}}}
function outpostView(D){if(!$("#opbox"))D.innerHTML=`<div class="head"><div class="t"><h1>Outpost</h1><div class="sub">Listening only. Who is out there?</div></div></div><div class="scroll" id="opbox"><div class="empty">Loading…</div></div>`;
 opLoad();clearInterval(opTimer);opTimer=setInterval(()=>{if(!document.hidden)opLoad()},4000)}
async function statusView(D){if(!$("#stbox"))D.innerHTML=`<div class="head"><div class="t"><h1 id="sth">System</h1><div class="sub" id="stsub"></div></div></div><div class="scroll" id="stbox"><div class="empty">Loading…</div></div>`;
 let i;try{i=await api("/api/info")}catch(e){return}if(!isSt())return;S.info=i;const st=i.stats||{},p=i.pi||{},rd=i.radio||{};
 const nf=st.noise_floor;const verdict=nf==null?"":nf>-90?["Heavy noise - range reduced","var(--red)"]:nf>-100?["Noisy - some interference","var(--amber)"]:nf<=-110?["Excellent - very quiet","var(--green)"]:["Good - normal background","var(--green)"];
 const up=s=>{s=Math.floor(s||0);const d=Math.floor(s/86400),h=Math.floor(s%86400/3600),m=Math.floor(s%3600/60);return(d?d+"d ":"")+(h?h+"h ":"")+m+"m"};
 $("#stsub").textContent="MeshTerm "+(i.version||"")+(i.offline?" · offline mode":"");
 $("#stbox").innerHTML=`<div class="cards">
 <div class="card"><h2>RADIO</h2><div class="big">${esc(i.node||"-")}</div><div style="color:${i.connected?"var(--green)":"var(--red)"}">${i.connected?"● connected":"● not connected"}</div>
 <div class="kv" style="margin-top:8px">${i.batt&&i.has_battery!==false?`<div>Battery</div><div>${esc(i.batt)}</div>`:""}
 ${rd.freq?`<div>Frequency</div><div>${(+rd.freq).toFixed(3)} MHz</div><div>Modulation</div><div>BW ${rd.bw} kHz · SF${rd.sf} · CR 4/${rd.cr}</div><div>TX power</div><div>${rd.tx_power} dBm</div>`:""}
 ${st.sent!=null?`<div>Packets</div><div>${st.sent} sent · ${st.recv} heard${st.recv_errors?" · "+st.recv_errors+" garbled":""}</div>`:""}</div>
 <div class="btns"><button class="btn" id="adv">Send advert</button><button class="btn" id="pmon">Packet monitor</button><button class="btn" id="nset">Node settings</button></div></div>
 <div class="card"><h2>SIGNAL</h2>${verdict?`<div class="big" style="font-size:20px;color:${verdict[1]}">${verdict[0]}</div>`:"<div style='color:var(--dim)'>Waiting for the radio…</div>"}
 <div class="kv" style="margin-top:6px">${nf!=null?`<div>Noise floor</div><div>${nf} dBm</div>`:""}${st.last_rssi!=null?`<div>Last packet</div><div>${st.last_rssi} dBm · SNR ${st.last_snr}</div>`:""}</div>
 <canvas id="sg" style="width:100%;height:110px;margin-top:8px"></canvas><div style="font-size:12px;color:var(--faint);display:flex;justify-content:space-between"><span>3h ago</span><span>noise floor (line) · packets (dots)</span><span>now</span></div></div>
 <div class="card"><h2>THIS PI</h2><div class="kv">${p.model?`<div>Model</div><div>${esc(p.model)}</div>`:""}${p.cpus&&p.cpus.length?`<div>CPU cores</div><div class="cores">${p.cpus.map((c,i)=>{const k=c<50?"var(--green)":c<80?"var(--amber)":"var(--red)";return `<div class="cb"><span>C${i+1}</span><div class="cbar"><i style="width:${Math.max(3,Math.min(100,c))}%;background:${k}"></i></div><b style="color:${k}">${Math.round(c)}%</b></div>`}).join("")}</div>${p.temp?`<div>Temp</div><div>${p.temp.toFixed(0)}°C${p.load!=null?" · load "+p.load.toFixed(2):""}</div>`:""}`:p.cpu!=null?`<div>CPU</div><div>${Math.round(p.cpu)}%${p.temp?" · "+p.temp.toFixed(0)+"°C":""}</div>`:""}
 ${p.mem_total?`<div>Memory</div><div>${Math.round(p.mem_used)} of ${Math.round(p.mem_total)} MB</div>`:""}${p.disk_total?`<div>Storage</div><div>${p.disk_free.toFixed(1)} GB free of ${p.disk_total.toFixed(0)} GB</div>`:""}
 ${p.wifi_dbm!=null?`<div>Wi-Fi</div><div>${p.wifi_dbm} dBm</div>`:""}${p.uptime?`<div>Up</div><div>${up(p.uptime)}</div>`:""}${p.ip?`<div>Address</div><div>${esc(p.ip)}</div>`:""}
 ${p.throttled?`<div>Power</div><div style="color:var(--amber)">under-voltage or throttling seen</div>`:""}</div></div>
 <div class="card" id="acard"><h2>AWAY FROM HOME</h2><div class="sm">Loading…</div></div>
 <div class="card" id="ncard"><h2>NOTIFICATIONS</h2><div class="sm">Loading…</div></div>
 <div class="card"><h2>LOOK</h2><div style="color:var(--dim);font-size:14px">Theme on this device</div><select id="thm" style="width:100%;margin-top:6px;background:var(--bg2);color:var(--text);border:1px solid var(--line);border-radius:12px;padding:10px;font-size:16px">${[["","Match the Pi ("+(THEMES.find(x=>x[0]==piTheme)||["","Normal"])[1]+")"],...THEMES].map(([k,l])=>`<option value="${k}" ${(lsGet("mt_theme")||"")==k?"selected":""}>${l}</option>`).join("")}</select></div>
 <div class="card"><h2>MORE</h2><div class="btns"><button class="btn" onclick="go('settings')">Settings</button><button class="btn" onclick="go('packets')">Packets</button><button class="btn" onclick="go('search')">Search</button><a class="btn" href="/screen" style="text-decoration:none">Pi screen (live picture)</a><button class="btn" id="rep">Report a problem</button><button class="btn" id="req">Request a feature</button><button class="btn mag" id="lo">Log out</button></div>
 <div style="color:var(--faint);font-size:13px;margin-top:10px">Tip: add this page to your home screen for a full-screen app.</div></div></div>`;
 notifyCard();awayCard();
 $("#thm").onchange=e=>{lsSet("mt_theme",e.target.value||null);applyTheme();drawSignal(S.info?.signal||[])};
 $("#pmon").onclick=showPackets;$("#nset").onclick=showSettings;$("#adv").onclick=async()=>{try{await api("/api/advert",{});toast("Advert sent")}catch(e){toast(e.message)}};
 $("#rep").onclick=()=>sendNote("report");$("#req").onclick=()=>sendNote("request");$("#lo").onclick=async()=>{await api("/api/logout",{}).catch(()=>{});location.reload()};
stFilter();drawSignal(i.signal||[])}
function stFilter(){const rad=S.tab=="radio";document.body.classList.toggle("rad",rad);document.body.classList.toggle("sys",!rad&&S.tab=="status");const h=$("#sth");if(h)h.textContent=rad?"Radio":"System";
 document.querySelectorAll("#stbox .card").forEach(c=>{const t=(c.querySelector("h2")||{}).textContent||"";const r=t=="RADIO"||t=="SIGNAL";c.style.display=(rad?r:!r)?"":"none"})}
function drawSignal(h,el){const c=el||$("#sg");if(!c)return;const dpr=devicePixelRatio||1,w=c.clientWidth,ht=c.clientHeight;c.width=w*dpr;c.height=ht*dpr;const g=c.getContext("2d");g.setTransform(dpr,0,0,dpr,0,0);
 g.fillStyle=css('--ink');g.fillRect(0,0,w,ht);const lo=-125,hi=-45,t1=S.info?.now||now(),t0=t1-3*3600,X=t=>(t-t0)/(t1-t0)*(w-36),Y=v=>ht-(Math.min(hi,Math.max(lo,v))-lo)/(hi-lo)*ht;
 g.strokeStyle=css("--line");g.fillStyle=css("--faint");g.font="11px system-ui";for(const v of[-110,-90,-70]){g.beginPath();g.moveTo(0,Y(v));g.lineTo(w-36,Y(v));g.stroke();g.fillText(v,w-32,Y(v)+4)}
 for(const p of h)if(p[2]!=null){g.fillStyle=(p[3]||0)>=5?"#46f0a0":(p[3]||0)>=-5?"#ffc04d":"#ff5a7a";g.beginPath();g.arc(X(p[0]),Y(p[2]),2.2,0,7);g.fill()}
 g.strokeStyle="#ff4fd8";g.lineWidth=2;g.beginPath();let f=1;for(const p of h)if(p[1]!=null){f?g.moveTo(X(p[0]),Y(p[1])):g.lineTo(X(p[0]),Y(p[1]));f=0}g.stroke()}

/* ---------- live updates ---------- */
/* ---------- away from home (Tailscale) ---------- */
async function awayCard(set){const el=$("#acard");if(!el)return;let a;try{a=set?await api("/api/away",set):await api("/api/away")}catch(e){toast(e.message);return}
 if(!$("#acard"))return;let h=`<h2>AWAY FROM HOME</h2>`;const here=a.url&&location.origin==a.url;
 if(a.offline)h+=`<div class="sm" style="color:var(--amber)">Offline mode is on, so this is off.</div>`;
 else if(a.busy)h+=`<div class="sm" style="color:var(--cyan)">${esc(a.msg||"Working on it…")}</div><div class="sm">Installing Tailscale the first time takes a minute or two.</div>`;
 else if(!a.installed)h+=`<div class="sm">Use this app anywhere your phone has signal, not just on home Wi-Fi - in the normal browser, nothing to install on the phone. The Pi does it with <b>Tailscale</b> (free). Set it up once:</div><div class="btns"><button class="btn mag" id="aset">Set up</button></div>`;
 else if(a.state=="Running"&&a.url)h+=`<div class="sm" style="color:var(--green);font-weight:600">${here?"You're connected through it right now.":"Ready."}</div>
  <div class="sm" style="margin-top:6px">Open this address on any phone or computer, anywhere - and add it to your home screen:</div>
  <div style="display:flex;gap:8px;align-items:center;margin-top:6px"><code style="flex:1;min-width:0;background:var(--bg2);border:1px solid var(--line);border-radius:10px;padding:8px 10px;font-size:14px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(a.url)}</code><button class="btn" id="acopy">Copy</button></div>
  ${a.web_on?"":`<div class="sm" style="color:var(--amber);margin-top:6px">Remote access is off on the Pi, so nothing will answer.</div>`}
  <div class="sm" style="margin-top:6px">It's on the internet, so the remote access password is what keeps it private - make it a good one.</div>
  <div class="btns"><a class="btn" href="${esc(a.url)}" style="text-decoration:none">Open it</a><button class="btn" id="aoff" style="border-color:var(--line);color:var(--dim)">Turn off</button></div>`;
 else if(a.state=="Running")h+=a.enable_url?`<div class="sm">One more step: Tailscale needs permission to give this Pi a public address (it's called Funnel). Allow it, then come back and press Turn on.</div><div class="btns"><a class="btn mag" href="${esc(a.enable_url)}" target="_blank" rel="noopener" style="text-decoration:none">Allow Funnel</a><button class="btn" id="aon">Turn on</button></div>`:`<div class="sm">Signed in. Press Turn on to make the address.</div><div class="btns"><button class="btn mag" id="aon">Turn on</button></div>`;
 else if(a.auth_url)h+=`<div class="sm">Almost done - sign in to Tailscale (or make a free account). You only do this once, and only for the Pi.</div><div class="btns"><a class="btn mag" href="${esc(a.auth_url)}" target="_blank" rel="noopener" style="text-decoration:none">Sign in to Tailscale</a></div>`;
 else h+=`<div class="sm">Tailscale is installed but turned off.</div><div class="btns"><button class="btn mag" id="aon">Turn on</button></div>`;
 if(a.error&&!a.busy)h+=`<div class="sm" style="color:var(--red);margin-top:6px">${esc(a.error)}</div>`;
 el.innerHTML=h;
 if($("#aset"))$("#aset").onclick=()=>awayCard({action:"setup"});if($("#aon"))$("#aon").onclick=()=>awayCard({action:"up"});
 if($("#aoff"))$("#aoff").onclick=()=>{if(confirm(here?"Turn off away-from-home access? This page will stop working until you're home.":"Turn off away-from-home access?"))awayCard({action:"down"})};
 if($("#acopy"))$("#acopy").onclick=async()=>{try{await navigator.clipboard.writeText(a.url);toast("Address copied")}catch(e){prompt("Copy the address",a.url)}};
 clearTimeout(awayCard.t);if(a.busy||(a.installed&&!a.url))awayCard.t=setTimeout(()=>{if(isSt())awayCard()},3000)}

/* ---------- notifications (sent by the Pi through the ntfy app) ---------- */
async function notifyCard(set){const el=$("#ncard");if(!el)return;let n;try{n=set?await api("/api/notify",set):await api("/api/notify")}catch(e){toast(e.message);return}
 const seg=(id,opts,cur)=>`<div class="seg" id="${id}">${opts.map(([k,l])=>`<button data-v="${k}" class="${cur==k?"on":""}">${l}</button>`).join("")}</div>`;
 el.innerHTML=`<h2>NOTIFICATIONS</h2><div class="sm">New messages pop up on your phone through the free <b>ntfy</b> app - even when this page is closed or you're away from home.</div>
 ${seg("nmode",[["off","Off"],["dm","Direct"],["all","All chats"]],n.mode)}
 ${n.mode!="off"?`<div class="sm" style="margin-top:10px">Show the message text</div>${seg("ntext",[["1","Yes"],["0","No, just who"]],n.text?"1":"0")}
 <div class="sm" style="margin-top:12px"><b>On your phone:</b> install <b>ntfy</b> from the App Store, tap <b>+</b>, and subscribe to this topic:</div>
 <div style="display:flex;gap:8px;align-items:center;margin-top:6px"><code style="flex:1;min-width:0;background:var(--bg2);border:1px solid var(--line);border-radius:10px;padding:8px 10px;font-size:15px;overflow:hidden;text-overflow:ellipsis">${esc(n.topic)}</code><button class="btn" id="ncopy">Copy</button></div>
 <div class="btns"><button class="btn mag" id="ntest">Send a test</button><button class="btn" id="nnew" style="border-color:var(--line);color:var(--dim)">New topic</button></div>
 <div class="sm" style="margin-top:8px">Keep the topic private - anyone who knows it could read your notifications. Muted chats never notify; busy channels notify at most every 20 seconds.${n.offline?" <b style='color:var(--amber)'>The Pi is in offline mode, so nothing is sent.</b>":""}</div>`:""}`;
 $("#nmode").onclick=e=>{const b=e.target.closest("button");if(b)notifyCard({mode:b.dataset.v})};
 if($("#ntext"))$("#ntext").onclick=e=>{const b=e.target.closest("button");if(b)notifyCard({text:b.dataset.v=="1"})};
 if($("#ncopy"))$("#ncopy").onclick=async()=>{try{await navigator.clipboard.writeText(n.topic);toast("Topic copied")}catch(e){prompt("Copy the topic",n.topic)}};
 if($("#ntest"))$("#ntest").onclick=async()=>{try{const j=await api("/api/notify",{test:1});toast(j.msg)}catch(e){toast(e.message)}};
 if($("#nnew"))$("#nnew").onclick=()=>{if(confirm("Make a new private topic? You'll need to subscribe to the new one in the ntfy app."))notifyCard({new_topic:1})}}

/* ---------- QR pop-up ---------- */
function showQR(title,url,m,help){if(!m||!m.length){toast("QR code not available");return}
 $("#mtitle").textContent=title;$("#mtext").textContent=help;const c=$("#qrc"),dpr=devicePixelRatio||1,px=c.clientWidth||300;
 $("#modal").classList.remove("hidden");const W=(c.clientWidth||px)*dpr;c.width=W;c.height=W;const g=c.getContext("2d"),n=m.length,q=4,cell=W/(n+2*q);
 g.fillStyle="#fff";g.fillRect(0,0,W,W);g.fillStyle="#000";for(let y=0;y<n;y++)for(let x=0;x<n;x++)if(m[y][x]=="1")g.fillRect(Math.floor((x+q)*cell),Math.floor((y+q)*cell),Math.ceil(cell),Math.ceil(cell));
 $("#mbtns").innerHTML=`<button class="btn" id="mcopy">Copy link</button>`;$("#mcopy").onclick=async()=>{try{await navigator.clipboard.writeText(url);toast("Link copied")}catch(e){prompt("Copy this link",url)}}}
/* message sounds: same notes as the Pi, played on this phone with Web Audio */
let AC=null;
function playNotes(notes){try{AC=AC||new (window.AudioContext||window.webkitAudioContext)();if(AC.state=="suspended")AC.resume();
 let t=AC.currentTime+0.03;const out=AC.createGain();out.gain.value=0.3;out.connect(AC.destination);
 for(const [f0,f1,d,w] of notes){if(f0){const bell=w=="bell",ring=bell?Math.max(d,0.7):d,o=AC.createOscillator(),g=AC.createGain();
   o.type=w=="tri"?"triangle":w=="square"?"square":"sine";o.frequency.setValueAtTime(f0,t);if(f1!=f0)o.frequency.linearRampToValueAtTime(f1,t+d);
   const pk=w=="square"?0.35:1;g.gain.setValueAtTime(0,t);g.gain.linearRampToValueAtTime(pk,t+0.006);
   if(bell)g.gain.exponentialRampToValueAtTime(0.001,t+ring);else g.gain.linearRampToValueAtTime(0,t+d);
   o.connect(g);g.connect(out);o.start(t);o.stop(t+ring+0.05);
   if(bell){const o2=AC.createOscillator(),g2=AC.createGain();o2.frequency.value=f0*2.76;g2.gain.setValueAtTime(0.3,t);g2.gain.exponentialRampToValueAtTime(0.001,t+0.4);o2.connect(g2);g2.connect(out);o2.start(t);o2.stop(t+0.45)}}
  t+=d}}catch(e){}}
async function openSounds(key,label){let j;try{j=await api("/api/sounds?key="+encodeURIComponent(key))}catch(e){toast(e.message);return}
 const st={tab:"chat",onpi:lsGet("mt_sndpi")=="1"};const kind=j.kind,allname=kind=="dm"?"All direct messages":"All channels";
 const byId=Object.fromEntries(j.sounds.map(x=>[x.id,x]));
 const draw=()=>{const cur=st.tab=="chat"?j.chat:j.default;
  const items=(st.tab=="chat"?[["","Default · "+byId[j.default].name]]:[]).concat(j.sounds.map(x=>[x.id,x.name]));
  $("#stitle").textContent=label||"Message sound";
  $("#sbody").innerHTML=`<div class="seg" id="stab"><button data-t="chat" class="${st.tab=="chat"?"on":""}">This chat</button><button data-t="all" class="${st.tab=="all"?"on":""}">${allname}</button></div>
  <div id="sgrid">${items.map(([k,n])=>`<button data-s="${k}" class="${k==cur?"on":""} ${k?"":"def"}">${k==cur?"● ":""}${esc(n)}</button>`).join("")}</div>
  <div class="sm" style="margin-top:8px;color:var(--dim)">${!j.on?"<b style='color:var(--amber)'>Sounds are off on the Pi (Settings on the Pi screen).</b> ":""}${j.muted?"<b style='color:var(--amber)'>This chat is muted.</b> ":""}Tap a sound to hear it here and pick it. The Pi plays it when a message arrives.</div>
  <label class="sm" style="display:flex;gap:8px;align-items:center;margin-top:8px"><input type="checkbox" id="sonpi" ${st.onpi?"checked":""}> Also play on the Pi when I tap</label>
  ${1?`<div class="btns even"><button class="btn" id="smute" style="${j.muted?"border-color:var(--amber);color:var(--amber)":""}">${j.muted?"Unmute chat":"Mute chat"}</button><button class="btn" id="snoc" style="${j.nocount?"border-color:var(--amber);color:var(--amber)":""}">${j.nocount?"Unread count: off":"Unread count: on"}</button><button class="btn" id="sdone">Done</button></div>`:""}
  ${j.rc?`<div class="rcbox"><b>RC'd in this chat</b>
   <div class="rcrow"><button class="btn${j.rc.auto?" on":""}" data-rc="auto">Auto RC'd: ${j.rc.auto?"on":"off"}</button><small class="rch">${esc(j.rc_auto)}</small></div>
   <div class="rcrow"><button class="btn${j.rc.confirm?" on":" warn"}" data-rc="confirm">${j.rc.confirm?"RC'd marks received":"RC'd = normal reply"}</button><small class="rch">${esc(j.rc_help["rc_confirm:"+(j.rc.confirm?1:0)])}</small></div>
   <div class="rcrow"><button class="btn${j.rc.show?" warn":" on"}" data-rc="show">RC'd bubbles: ${j.rc.show?"shown":"hidden"}</button><small class="rch">${esc(j.rc_help["rc_show:"+(j.rc.show?1:0)])}</small></div>
   ${j.rc.show?"":`<div class="rcrow"><button class="btn${j.rc.beep?" on":""}" data-rc="beep">RC'd sound: ${j.rc.beep?"on":"off"}</button><small class="rch">${esc(j.rc_help["rc_beep:"+(j.rc.beep?1:0)]||"")}</small></div>`}
   <div class="rcw">${esc(j.rc_warn)}</div></div>`:""}`;
  $("#stab").querySelectorAll("button").forEach(b=>b.onclick=()=>{st.tab=b.dataset.t;draw()});
  $("#sonpi").onchange=e=>{st.onpi=e.target.checked;lsSet("mt_sndpi",st.onpi?"1":"")};
  $("#sgrid").querySelectorAll("button").forEach(b=>b.onclick=async()=>{const sid=b.dataset.s,play=sid||j.default;playNotes(byId[play].notes);
   if(st.onpi)api("/api/sounds",{play}).catch(()=>{});
   try{const r=await api("/api/sounds",{key:st.tab=="chat"?key:"_"+kind,sound:sid});if(st.tab=="chat")j.chat=sid;else j.default=sid||j.default;toast(r.msg);draw()}catch(e){toast(e.message)}});
  $("#smute").onclick=async()=>{try{const r=await api("/api/mute",{key});j.muted=r.muted;toast(r.msg);draw();refresh()}catch(e){toast(e.message)}};
  $("#snoc").onclick=async()=>{try{const r=await api("/api/nocount",{key});j.nocount=r.nocount;toast(r.msg);draw();refresh()}catch(e){toast(e.message)}};
  $("#sbody").querySelectorAll("[data-rc]").forEach(b=>b.onclick=async()=>{const w=b.dataset.rc,on=!j.rc[w];
   try{const r=w=="auto"?await api("/api/autorc",{key,on}):await api("/api/rcopt",{key,which:w,on});j.rc[w]=r.on;toast(r.msg);draw();
    if(S.open==key)loadMsgs(key);refresh()}catch(e){toast(e.message)}});
  $("#sdone").onclick=closeSounds};
 draw();$("#smodal").classList.remove("hidden")}
function closeSounds(){$("#smodal").classList.add("hidden");if(S.tab=="chats"&&S.open)renderAll()}
$("#sclose").onclick=closeSounds;$("#smodal").onclick=e=>{if(e.target.id=="smodal")closeSounds()};
function closeModal(){$("#modal").classList.add("hidden")}
$("#mclose").onclick=closeModal;$("#modal").onclick=e=>{if(e.target.id=="modal")closeModal()};

/* ---------- home: the Pi's dashboard ---------- */
function sunTimes(lat,lon,d){const r=Math.PI/180,J=Date.UTC(d.getFullYear(),d.getMonth(),d.getDate(),12)/864e5+2440587.5,n=Math.ceil(J-2451545+.0008),Js=n-lon/360,
 M=(357.5291+.98560028*Js)%360,C=1.9148*Math.sin(M*r)+.02*Math.sin(2*M*r)+.0003*Math.sin(3*M*r),L=(M+C+282.9372)%360,
 Jt=2451545+Js+.0053*Math.sin(M*r)-.0069*Math.sin(2*L*r),sd=Math.sin(L*r)*Math.sin(23.4397*r),cd=Math.cos(Math.asin(sd)),
 cw=(Math.sin(-.833*r)-Math.sin(lat*r)*sd)/(Math.cos(lat*r)*cd);if(cw<-1||cw>1)return null;const w=Math.acos(cw)/r/360,t=j=>new Date((j-2440587.5)*864e5);return[t(Jt-w),t(Jt+w)]}
const dur=s=>{s=Math.floor(s||0);const d=Math.floor(s/86400),h=Math.floor(s%86400/3600),m=Math.floor(s%3600/60);return d?d+"d "+h+"h":h?h+"h "+m+"m":m+"m"};
function homeView(D){D.innerHTML=`<div class="scroll" style="display:flex;flex-direction:column"><div class="pills" id="hpills"></div><div id="home">
 <div class="tile" style="grid-area:clock;--ac:var(--cyan);cursor:default"><div class="hid"><b>${esc(S.state?.node||"MeshTerm")}</b><span id="hsub"></span></div><div id="h-clock"></div></div>
 <div class="tile" style="grid-area:batt;--ac:var(--green)" id="h-batt" onclick="go('status')"></div>
 <div class="tile" style="grid-area:sig;--ac:var(--mag)" id="h-sig" onclick="go('status')"></div>
 <div class="tile" style="grid-area:msgs;--ac:var(--blue);cursor:default" id="h-msgs"></div>
 <div class="tile" style="grid-area:pk;--ac:var(--green)" id="h-pk" onclick="go('packets')"><div class="th"><b>Packets</b><span id="h-rsub"></span></div><div class="hpk" id="hpk"><div class="empty">Listening…</div></div></div>
 <div class="tile" style="grid-area:nodes;--ac:var(--amber)" id="h-nodes" onclick="go('nodes')"></div>
 <div class="tile" style="grid-area:radio;--ac:var(--purple)" id="h-radio" onclick="go('status')"></div>
 <div class="tile" style="grid-area:traf;--ac:var(--cyan)" id="h-traf" onclick="go('packets')"></div>
 <div class="tile" style="grid-area:sys;--ac:var(--blue)" id="h-sys" onclick="go('status')"></div></div></div>`;
 homePk();
 homeLayout();homeClock();homeMsgs();homeNodes();if(S.info)homeFill(S.info);homeInfo()}
function homeClock(){const el=$("#h-clock");if(!el)return;const d=new Date(Date.now()+S.offset*1000);
 const p=d.toLocaleTimeString([], {hour:"numeric",minute:"2-digit"}).split(" "),sec=":"+String(d.getSeconds()).padStart(2,"0");
 const rows=[];if(S.me&&(S.me.lat||S.me.lon)){const st=sunTimes(S.me.lat,S.me.lon,d);if(st)rows.push(["Sunrise",hm(st[0]/1000),"var(--amber)"],["Sunset",hm(st[1]/1000),"var(--mag)"],["Daylight",dur((st[1]-st[0])/1000),""])}
 const pi=S.info?.pi||{};if(pi.uptime)rows.push(["Pi up",dur(pi.uptime),""]);if(pi.ntp!=null)rows.push(["Clock",pi.ntp?"NTP synced":"not synced",pi.ntp?"var(--green)":"var(--amber)"]);
 el.innerHTML=`<div style="flex:1;min-width:210px"><div class="sm" style="font-weight:600">${d.toLocaleDateString([], {weekday:"long",month:"long",day:"numeric",year:"numeric"})}</div>
 <div class="clk">${p[0]}<small>${sec}</small>${p[1]?`<sup>${p[1]}</sup>`:""}</div></div>
 <div class="tk" style="min-width:150px">${rows.map(([k,v,c])=>`<div>${k}</div><div style="${c?"color:"+c:""}">${v}</div>`).join("")}</div>`}
function homeMsgs(){const el=$("#h-msgs");if(!el)return;const cs=(S.state?.convs||[]).filter(c=>c.last).sort((a,b)=>b.last.ts-a.last.ts).slice(0,wide?6:5);
 const un=(S.state?.convs||[]).reduce((a,c)=>a+(c.muted?0:c.unread),0);
 el.innerHTML=`<div class="th"><b>Messages</b><span>${un?un+" unread":"all read"}</span></div>`+(cs.length?cs.map(c=>`<div class="mrow" data-k="${esc(c.key)}" style="cursor:pointer">
 <span class="tm">${hm(c.last.ts)}</span><span class="cv">${esc(c.label)}</span><span class="tx"><span style="color:${c.last.dir=="out"?"var(--green)":ncol(c.last.who)}">${esc(c.last.dir=="out"?"You":c.last.who||"")}</span>${c.last.who||c.last.dir=="out"?": ":""}${esc(c.last.text)}</span></div>`).join(""):`<div class="sm">Waiting for messages…</div>`);
 for(const r of el.querySelectorAll(".mrow"))r.onclick=()=>openChat(r.dataset.k)}
function homeNodes(){const el=$("#h-nodes");if(!el)return;const t=now(),ns=S.nodes,h24=ns.filter(n=>t-(n.heard||0)<86400).length,h1=ns.filter(n=>t-(n.heard||0)<3600).length,reps=ns.filter(n=>n.type==2).length;
 el.innerHTML=`<div class="th"><b>Nodes</b><span>${ns.length} known</span></div><div><span class="bigv">${h24}</span> <span class="sm">heard 24h</span></div>
 <div class="sm" style="margin:4px 0 6px">${h1} in last hour · ${reps} repeaters</div>`}
async function homeInfo(){try{const i=await api("/api/info");S.info=i;if(S.tab=="home")homeFill(i)}catch(e){}}
function homePills(i){const el=$("#hpills");if(!el)return;const p=i.pi||{},rd=i.radio||{},H=document.documentElement.dataset;
 const cap=x=>String(x||"").charAt(0).toUpperCase()+String(x||"").slice(1);
 const th=(THEMES.find(x=>x[0]==H.theme)||[0,cap(H.theme)])[1].split(" ")[0],sk=cap(H.skin||"classic");
 const net=i.offline?["⚠ OFFLINE MODE","amber"]:!p.ip?["NO NETWORK","amber"]:p.wifi_dbm!=null?["● WI-FI "+p.wifi_dbm+" dBm",p.wifi_dbm>-72?"green":"amber"]:["● ETHERNET","green"];
 const pl=(t,c,a,k)=>`<button class="pill${k?" lk":""}" style="--pc:var(--${c})" data-a="${a}">${esc(t)}</button>`;
 el.innerHTML=(i.connected?pl("● LINKED "+(rd.freq?(+rd.freq).toFixed(3)+" MHz":""),"green","-"):pl("NOT LINKED","red","-"))+(i.connected?pl("USB OK","green","-"):"")+pl(net[0],net[1],"-")+'<span class="sp"></span>'+
 pl("Theme: "+th,"purple","theme",1)+pl("Layout: "+cap(layName()),"green","layout",1)+pl("Look: "+sk,"mag","skin",1);
 el.querySelectorAll(".pill").forEach(b=>b.onclick=async()=>{const a=b.dataset.a;if(a=="-")return;try{const j=await api("/api/settings2",{id:a});if(a!="offline")lsSet("mt_theme",null);if(j.msg)toast(j.msg);refresh().catch(()=>{});homeInfo()}catch(e){toast(e.message)}})}
function homeFill(i){if(!$("#home"))return;homePills(i);const st=i.stats||{},p=i.pi||{},rd=i.radio||{};
 $("#hsub").innerHTML=(i.connected?"<span style='color:var(--green)'>●</span> connected":"<span style='color:var(--red)'>● radio not connected</span>")+" · MeshTerm "+esc(i.version||"")+(i.offline?" · offline mode":"");
 // battery or power
 const pth=p.throttled||0,pl=pth&1?2:pth&6?1:pth&0x10000?1:0,pst=pth&1?"UNDER-VOLTAGE":pth&6?"slowed":pth&0x10000?"OK (dipped earlier)":"OK",pv=p.v5!=null?p.v5:null,plv=pv!=null?Math.max(pl,pv<4.65?2:pv<4.8?1:0):pl,ppt=(pv!=null?pv.toFixed(2)+" V  ":"")+pst,ppc=["var(--green)","var(--amber)","var(--red)"][plv];
 const ov=i.power||["GOOD",0,""],ovc=["var(--green)","var(--amber)","var(--red)"][ov[1]],ovt=ov[0]+(ov[2]?" ("+ov[2]+")":"");
 const v=parseFloat(i.batt);let b;if(i.has_battery!==false&&v>0){const pct=Math.max(0,Math.min(100,Math.round((v-3.3)/.9*100)));
  b=`<div class="th"><b>Battery</b><span>${v.toFixed(2)} V</span></div><div class="bigv">${pct}%</div><div class="hbar"><i style="width:${pct}%;background:${pct<20?"var(--red)":pct<40?"var(--amber)":"var(--green)"}"></i></div><div class="sm">radio battery</div><div class="sm" style="color:${ppc}">Pi input ${ppt}</div><div class="sm" style="color:${ovc};font-weight:700">Overall ${ovt}</div>`}
 else{const th=p.throttled||0,[pw,pc]=th&1?["Under-voltage now","var(--red)"]:th&6?["Slowed (heat/power)","var(--amber)"]:th&0x10000?["OK now (low seen)","var(--amber)"]:["OK","var(--green)"];
  b=`<div class="th"><b>Power</b><span>USB</span></div><div class="bigv" style="font-size:24px;color:${pc}">${pw}</div><div class="sm">Powered over USB, no battery fitted</div><div class="tk" style="flex:0 0 auto"><div>Radio supply</div><div>${v>0?v.toFixed(2)+" V":(parseFloat(st.battery_mv)>0?(st.battery_mv/1000).toFixed(2)+" V":"-")}</div><div>Pi input</div><div style="color:${ppc}">${esc(ppt)}</div><div>Overall</div><div style="color:${ovc};font-weight:700">${esc(ovt)}</div><div>CPU temp</div><div>${p.temp!=null?p.temp.toFixed(0)+"°C":"-"}</div><div>Throttled</div><div>${th?"yes":"no"}</div></div>`}
 $("#h-batt").innerHTML=b;
 // signal
 const nf=st.noise_floor,vd=nf==null?["Waiting…","var(--dim)"]:nf>-90?["Heavy noise","var(--red)"]:nf>-100?["Noisy","var(--amber)"]:nf<=-110?["Excellent","var(--green)"]:["Good","var(--green)"];
 $("#h-sig").innerHTML=`<div class="th"><b>Signal</b><span>${nf!=null?nf+" dBm floor":""}</span></div><div class="bigv" style="font-size:24px;color:${vd[1]}">${vd[0]}</div>
 <div class="sm">${st.last_rssi!=null?`last ${st.last_rssi} dBm · SNR ${st.last_snr}`:""}</div><canvas id="hsg" style="width:100%;height:70px;margin-top:6px;border-radius:8px"></canvas>`;drawSignal(i.signal||[],$("#hsg"));
 // radio
 $("#h-radio").innerHTML=`<div class="th"><b>Radio</b><span>${esc([rd.model,rd.fw].filter(Boolean).join(" "))}</span></div><div class="tk">
 ${rd.freq?`<div>Freq</div><div>${(+rd.freq).toFixed(3)} MHz</div><div>Mode</div><div>BW${rd.bw} SF${rd.sf} CR${rd.cr}</div>`:""}
 ${rd.path_hash?`<div>Path/ACK</div><div>${rd.path_hash}-byte / ${rd.multi_acks?"double":"single"}</div>`:""}${rd.tx_power!=null?`<div>TX power</div><div>${rd.tx_power} dBm</div>`:""}</div>`;
 // traffic: packets/min gauge (last 15 min), like the Pi screen
 const up=st.uptime_secs||0,duty=up?100*(st.tx_air_secs||0)/up:0,gg=i.gauge||{},rt=gg.rate||0,GM=gg.scale||20,fv=x=>x==null?"--":Math.round(x);
 const heat=f=>{f=Math.max(0,Math.min(1,f));const g=[48,209,88],y=[255,214,10],r=[216,37,59],h=f<.5,a=h?g:y,b=h?y:r,t=h?f/.5:(f-.5)/.5;return"rgb("+[0,1,2].map(k=>Math.round(a[k]+(b[k]-a[k])*t)).join(",")+")"},zc=heat(gg.heat||0);
 const pt=(v,r)=>{const a=Math.PI*(1-v);return(100+r*Math.cos(a)).toFixed(1)+" "+(100-r*Math.sin(a)).toFixed(1)},band=(v0,v1,c)=>{let o="",n="";for(let k=0;k<=12;k++){o+=(k?"L":"M")+pt(v0+(v1-v0)*k/12,92)}for(let k=12;k>=0;k--){n+="L"+pt(v0+(v1-v0)*k/12,66)}return`<path d="${o}${n}Z" fill="${c}"/>`};
 const na=Math.PI*(1-Math.min(rt,GM)/GM),cs=gg.cats||{},CL=[["Adverts","var(--amber)",cs.adv||0],["Messages","var(--blue)",cs.msg||0],["Acks","var(--dim)",cs.ack||0],["Other","var(--cyan)",cs.oth||0]].filter(x=>x[2]),tot=CL.reduce((a,x)=>a+x[2],0);
 $("#h-traf").innerHTML=`<div class="th"><b>Traffic</b><span style="color:${zc}">${rt}/min</span></div><div class="sm">now ${fv(gg.now)} · floor ${fv(gg.floor)} · peak ${fv(gg.peak)} · ${gg.mins||15}m</div>
 <div style="flex:1;min-height:36px;overflow:hidden;padding:2px 0"><svg viewBox="-14 -6 228 140" style="width:100%;height:100%;display:block">${band(0,.25,"var(--green)")}${band(.25,.75,"var(--amber)")}${band(.75,1,"var(--red)")}<line x1="100" y1="100" x2="${(100+78*Math.cos(na)).toFixed(1)}" y2="${(100-78*Math.sin(na)).toFixed(1)}" stroke="#f5f5fa" stroke-width="4" stroke-linecap="round"/><circle cx="100" cy="100" r="7" fill="#f5f5fa"/><text x="100" y="128" text-anchor="middle" font-size="20" font-weight="700" fill="currentColor">${rt}</text></svg></div>
 <div class="sm" style="text-align:center">packets / min</div>${tot?`<div class="trb" style="display:flex;height:8px;border-radius:4px;overflow:hidden;margin:4px 0;background:#282830">${CL.map(x=>`<i style="width:${100*x[2]/tot}%;background:${x[1]}"></i>`).join("")}</div><div class="sm trl" style="display:flex;gap:10px;flex-wrap:wrap;font-size:11px">${CL.map(x=>`<span><i style="display:inline-block;width:7px;height:7px;border-radius:50%;background:${x[1]};margin-right:3px"></i>${x[0]} ${Math.floor(100*x[2]/tot)}%</span>`).join("")}</div>`:""}<div class="sm" style="font-size:12px">rx ${st.recv||0} · tx ${st.sent||0} · airtime ${duty.toFixed(1)}%</div>`;
 // system
 const t=p.temp,cpu=p.cpu,rows=[];rows.push([p.cpus&&p.cpus.length?"CPU cores":"CPU",[p.cpus&&p.cpus.length?p.cpus.map(c=>Math.round(c)).join("·")+"%":cpu!=null?Math.round(cpu)+"% busy":"",t!=null?t.toFixed(0)+"°C":""].filter(Boolean).join(" · ")||"-",(t||0)>75||(cpu||0)>90||Math.max(0,...(p.cpus||[]))>95?"var(--red)":(t||0)>65?"var(--amber)":""]);
 if(p.mem_total){const pc=100*p.mem_used/p.mem_total;rows.push(["Memory",`${Math.round(p.mem_used)} / ${Math.round(p.mem_total)} MB`,pc>90?"var(--red)":pc>75?"var(--amber)":""])}
 if(p.disk_total)rows.push(["Disk",`${p.disk_free.toFixed(1)} GB free`,p.disk_free<.5?"var(--red)":p.disk_free<2?"var(--amber)":""]);
 if(p.uptime)rows.push(["Uptime",dur(p.uptime),""]);rows.push(["IP",(p.ip||"offline")+(p.wifi_dbm!=null?` · ${p.wifi_dbm} dBm`:""),""]);
 const cp=p.cpus||[],pr=(p.procs||[]).slice(0,4),PC=["var(--cyan)","var(--purple)","var(--amber)","var(--mag)"];if(cp.length)rows.shift();
 const lc=c=>c<50?"var(--green)":c<80?"var(--amber)":"var(--red)";
 $("#h-sys").innerHTML=`<div class="th"><b>System</b><span>${esc(cp.length?(p.model||"this Pi").split(" Model")[0]+(t!=null?" · "+t.toFixed(0)+"°C":""):(p.model||"this Pi"))}</span></div>${cp.length?`<div class="cores">${cp.map((c,i)=>`<div class="cb"><span>C${i+1}</span><div class="cbar"><i style="width:${Math.max(3,Math.min(100,c))}%;background:${lc(c)}"></i></div><b style="color:${lc(c)}">${Math.round(c)}%</b></div>`).join("")}</div>`:""}${pr.length?`<div class="who"><div class="stk">${pr.map((q,i)=>`<i style="width:${Math.max(1,Math.min(100,q.p))}%;background:${PC[i%4]}"></i>`).join("")}</div><div class="leg">${pr.map((q,i)=>`<span><i style="background:${PC[i%4]}"></i>${esc(q.n)}</span><b style="color:${PC[i%4]}">${Math.round(q.p)}%</b>`).join("")}</div></div>`:""}<div class="tk">${rows.map(([k,v,c])=>`<div>${k}</div><div style="${c?"color:"+c:""}">${esc(v)}</div>`).join("")}</div>`}

async function refresh(){const st=await api("/api/state?lite=1");if(st.version){if(window.mtVer&&window.mtVer!=st.version&&!/^(INPUT|TEXTAREA)$/.test((document.activeElement||{}).tagName||"")){location.reload();return}window.mtVer=st.version}S.state=st;S.me=st.me;if(st.layout!==undefined&&st.layout!=piLay){piLay=st.layout;lsSet("mt_pilay",piLay);homeLayout()}if((st.theme&&st.theme!=piTheme)||(st.skin&&st.skin!=piSkin)){if(st.theme&&st.theme!=piTheme)lsSet("mt_theme",null);if(st.theme)piTheme=st.theme;if(st.skin)piSkin=st.skin;lsSet("mt_pitheme",piTheme);lsSet("mt_piskin",piSkin);applyTheme();homeLayout()}S.offset=st.now-Date.now()/1000;
 if(S.tab=="chats"){renderList();renderNav();if(S.open){const c=conv();if(c&&c.unread)api("/api/read",{key:S.open}).catch(()=>{});await loadMsgs(S.open)}}else renderNav();if(S.tab=="home")homeMsgs()}
async function loadNodes(){try{const j=await api("/api/nodes");S.nodes=j.nodes;S.me=j.me;S.nodesT=Date.now();
 if(wide&&S.tab=="nodes"&&!S.node){const k=lsGet("mt_lastnode");if(k&&S.nodes.some(n=>n.key==k)){S.node=k;renderAll()}}
 if(S.tab=="nodes"){if($("#nlist"))fillNodes();else renderList()}if(S.tab=="map")drawMarkers();if(S.tab=="home")homeNodes()}catch(e){}}
async function live(){for(;;){try{const j=await api("/api/wait?sig="+S.sig);if(j.sig!=S.sig){S.sig=j.sig;await refresh()}}catch(e){if(e.message=="login")return;await new Promise(r=>setTimeout(r,3000))}}}
setInterval(()=>{if(document.hidden||S.tab!="home")return;homeClock()},1000);
setInterval(()=>{if(!document.hidden&&S.tab=="home")homeInfo()},5000);
setInterval(()=>{if(document.hidden)return;if(["home","nodes","map"].includes(S.tab)&&Date.now()-(S.nodesT||0)>20000)loadNodes();if(isSt())statusView($("#detail"));
 if(S.tab=="chats")renderList()},15000);
document.addEventListener("visibilitychange",()=>{if(!document.hidden)refresh().catch(()=>{})});

/* ---------- login / start ---------- */
function showLogin(){$("#app").classList.add("hidden");$("#login").classList.remove("hidden");setTimeout(()=>$("#pw").focus(),50)}
$("#lf").onsubmit=async e=>{e.preventDefault();const r=await fetch("/api/login",{method:"POST",headers:{"Content-Type":"application/json","X-MeshTerm":"1"},body:JSON.stringify({password:$("#pw").value})});
 if(r.ok){$("#login").classList.add("hidden");start()}else{const j=await r.json().catch(()=>({}));$("#lerr").textContent=j.error||"Login failed"}};
async function start(){try{await refresh()}catch(e){return}$("#app").classList.remove("hidden");$("#login").classList.add("hidden");
 const h=location.hash.slice(1);if(ALLT.includes(h))S.tab=h;if(wide&&S.tab=="chats"&&!S.open){const k=lastChat()||(S.state.convs[0]&&S.state.convs[0].key);if(k)S.open=k}
 renderAll();if(S.open)loadMsgs(S.open,true);loadNodes();S.sig=S.state.sig;live()}
start();
</script></body></html>
"""

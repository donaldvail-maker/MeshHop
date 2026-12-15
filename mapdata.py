#!/usr/bin/python3
"""Offline vector maps for MeshTerm.

Map data is the Protomaps daily build of OpenStreetMap (ODbL), a single PMTiles archive that
Protomaps publishes for exactly this kind of use: you download only the part you need with HTTP
range requests. A region is stored on the SD card as a small SQLite file (*.mtmap) and drawn
locally by MeshTerm, so the map works with no internet.

    python3 mapdata.py download --name California --bbox -124.5,32.5,-114.1,42.0 --maxzoom 15 --out x.mtmap
    python3 mapdata.py info x.mtmap

The dashboard runs "download" as a separate process and reads progress from <out>.status.
"""
import json
import math
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.request
import zlib
from bisect import bisect_right

UA = "MeshTerm offline maps (Raspberry Pi MeshCore terminal)"
BUILD_URL = "https://build.protomaps.com/{date}.pmtiles"
ATTRIBUTION = "© OpenStreetMap contributors · Protomaps"

# name, (west, south, east, north)
REGIONS = [
    ("Whole USA (lower 48)", (-125.0, 24.4, -66.9, 49.4)),
    ("Western US", (-125.0, 31.3, -102.0, 49.0)),
    ("West Coast (CA, OR, WA)", (-124.9, 32.5, -114.1, 49.0)),
    ("Alabama", (-88.48, 30.14, -84.89, 35.01)), ("Alaska", (-179.9, 51.2, -129.9, 71.4)),
    ("Arizona", (-114.82, 31.33, -109.04, 37.0)), ("Arkansas", (-94.62, 33.0, -89.64, 36.5)),
    ("California", (-124.48, 32.53, -114.13, 42.01)), ("Colorado", (-109.06, 36.99, -102.04, 41.0)),
    ("Connecticut", (-73.73, 40.98, -71.79, 42.05)), ("Delaware", (-75.79, 38.45, -75.05, 39.84)),
    ("Florida", (-87.63, 24.52, -80.03, 31.0)), ("Georgia", (-85.61, 30.36, -80.84, 35.0)),
    ("Hawaii", (-160.25, 18.91, -154.81, 22.24)), ("Idaho", (-117.24, 41.99, -111.04, 49.0)),
    ("Illinois", (-91.51, 36.97, -87.5, 42.51)), ("Indiana", (-88.1, 37.77, -84.78, 41.76)),
    ("Iowa", (-96.64, 40.38, -90.14, 43.5)), ("Kansas", (-102.05, 36.99, -94.59, 40.0)),
    ("Kentucky", (-89.57, 36.5, -81.96, 39.15)), ("Louisiana", (-94.04, 28.93, -88.82, 33.02)),
    ("Maine", (-71.08, 42.98, -66.95, 47.46)), ("Maryland", (-79.49, 37.91, -75.05, 39.72)),
    ("Massachusetts", (-73.51, 41.24, -69.93, 42.89)), ("Michigan", (-90.42, 41.7, -82.41, 48.31)),
    ("Minnesota", (-97.24, 43.5, -89.49, 49.38)), ("Mississippi", (-91.66, 30.17, -88.1, 35.0)),
    ("Missouri", (-95.77, 35.99, -89.1, 40.61)), ("Montana", (-116.05, 44.36, -104.04, 49.0)),
    ("Nebraska", (-104.05, 40.0, -95.31, 43.0)), ("Nevada", (-120.01, 35.0, -114.04, 42.0)),
    ("New Hampshire", (-72.56, 42.7, -70.61, 45.31)), ("New Jersey", (-75.56, 38.93, -73.89, 41.36)),
    ("New Mexico", (-109.05, 31.33, -103.0, 37.0)), ("New York", (-79.76, 40.5, -71.86, 45.02)),
    ("North Carolina", (-84.32, 33.84, -75.46, 36.59)), ("North Dakota", (-104.05, 45.94, -96.55, 49.0)),
    ("Ohio", (-84.82, 38.4, -80.52, 41.98)), ("Oklahoma", (-103.0, 33.62, -94.43, 37.0)),
    ("Oregon", (-124.57, 41.99, -116.46, 46.29)), ("Pennsylvania", (-80.52, 39.72, -74.69, 42.27)),
    ("Rhode Island", (-71.86, 41.15, -71.12, 42.02)), ("South Carolina", (-83.35, 32.03, -78.54, 35.22)),
    ("South Dakota", (-104.06, 42.48, -96.44, 45.95)), ("Tennessee", (-90.31, 34.98, -81.65, 36.68)),
    ("Texas", (-106.65, 25.84, -93.51, 36.5)), ("Utah", (-114.05, 37.0, -109.04, 42.0)),
    ("Vermont", (-73.44, 42.73, -71.46, 45.02)), ("Virginia", (-83.68, 36.54, -75.24, 39.47)),
    ("Washington", (-124.85, 45.54, -116.92, 49.0)), ("West Virginia", (-82.64, 37.2, -77.72, 40.64)),
    ("Wisconsin", (-92.89, 42.49, -86.25, 47.08)), ("Wyoming", (-111.06, 40.99, -104.05, 45.01)),
]
WORLD = ("World overview", (-180.0, -85.0, 180.0, 85.0), 6)
DETAILS = [(15, "Street level (buildings)"), (13, "Town level (~5× smaller)"), (10, "Regional (~50× smaller)")]


# ------------------------------------------------------------------ tile ids (PMTiles v3, Hilbert)
def _rot(s, x, y, rx, ry):
    if ry == 0:
        if rx == 1:
            x, y = s - 1 - x, s - 1 - y
        x, y = y, x
    return x, y


def _acc(z):
    return ((1 << (2 * z)) - 1) // 3


def _xy2d(z, x, y):
    d, s = 0, (1 << z) >> 1
    while s > 0:
        rx = 1 if x & s else 0
        ry = 1 if y & s else 0
        d += s * s * ((3 * rx) ^ ry)
        x, y = _rot(s, x, y, rx, ry)
        s >>= 1
    return d


def zxy_to_id(z, x, y):
    return _acc(z) + _xy2d(z, x, y)


def lonlat_to_tile(lon, lat, z):
    lat = max(-85.0511, min(85.0511, lat))
    n = 1 << z
    x = int((lon + 180.0) / 360.0 * n)
    y = int((1.0 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2.0 * n)
    return max(0, min(n - 1, x)), max(0, min(n - 1, y))


def bbox_ranges(bbox, minzoom, maxzoom):
    """Tile-id ranges [a, b) covering bbox for zooms minzoom..maxzoom (few ranges, thanks to Hilbert order)."""
    w, s, e, n = bbox
    out = []
    for z in range(minzoom, maxzoom + 1):
        x0, y0 = lonlat_to_tile(w, n, z)
        x1, y1 = lonlat_to_tile(e, s, z)
        base = _acc(z)

        def rec(l, x, y):
            k = z - l
            cx0, cx1 = x << k, ((x + 1) << k) - 1
            cy0, cy1 = y << k, ((y + 1) << k) - 1
            if cx1 < x0 or cx0 > x1 or cy1 < y0 or cy0 > y1:
                return
            if (cx0 >= x0 and cx1 <= x1 and cy0 >= y0 and cy1 <= y1) or k == 0:
                d = _xy2d(l, x, y)
                out.append((base + (d << (2 * k)), base + ((d + 1) << (2 * k))))
                return
            for dx in (0, 1):
                for dy in (0, 1):
                    rec(l + 1, 2 * x + dx, 2 * y + dy)
        rec(0, 0, 0)
    out.sort()
    merged = []
    for a, b in out:
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    return [tuple(r) for r in merged]


def bbox_km2(bbox):
    w, s, e, n = bbox
    return abs(e - w) * 111.32 * abs(n - s) * 110.57 * math.cos(math.radians((n + s) / 2))


def estimate_bytes(bbox, maxzoom):
    """Rough download size before the exact figure is known (calibrated on US regions)."""
    per_km2_z15 = 1900.0
    return int(bbox_km2(bbox) * per_km2_z15 / (2.6 ** (15 - maxzoom))) + 30_000_000


# ------------------------------------------------------------------ PMTiles over HTTP
def _uvarint(b, i):
    r = s = 0
    while True:
        c = b[i]
        i += 1
        r |= (c & 0x7F) << s
        if c < 0x80:
            return r, i
        s += 7


def parse_directory(raw):
    n, i = _uvarint(raw, 0)
    ids, runs, lens, offs = [0] * n, [0] * n, [0] * n, [0] * n
    last = 0
    for k in range(n):
        v, i = _uvarint(raw, i)
        last += v
        ids[k] = last
    for k in range(n):
        runs[k], i = _uvarint(raw, i)
    for k in range(n):
        lens[k], i = _uvarint(raw, i)
    for k in range(n):
        v, i = _uvarint(raw, i)
        offs[k] = offs[k - 1] + lens[k - 1] if (v == 0 and k > 0) else v - 1
    return ids, runs, lens, offs


class Remote:
    def __init__(self, url):
        self.url = url
        self.bytes = 0

    def get(self, off, length, tries=6):
        for attempt in range(tries):
            try:
                req = urllib.request.Request(self.url, headers={"User-Agent": UA,
                                                                "Range": f"bytes={off}-{off + length - 1}"})
                with urllib.request.urlopen(req, timeout=60) as r:
                    data = r.read()
                if len(data) != length:
                    raise IOError(f"short read {len(data)}/{length}")
                self.bytes += length
                return data
            except urllib.error.HTTPError as e:
                if e.code in (404, 410):
                    raise
                time.sleep(min(60, 3 * 2 ** attempt))
            except Exception:
                if attempt == tries - 1:
                    raise
                time.sleep(min(60, 3 * 2 ** attempt))

    def header(self):
        b = self.get(0, 16384)
        if b[:7] != b"PMTiles" or b[7] != 3:
            raise IOError("not a PMTiles v3 archive")
        u = [int.from_bytes(b[8 + 8 * i:16 + 8 * i], "little") for i in range(11)]
        h = dict(root_off=u[0], root_len=u[1], meta_off=u[2], meta_len=u[3], leaf_off=u[4], leaf_len=u[5],
                 data_off=u[6], data_len=u[7], icomp=b[97], tcomp=b[98], ttype=b[99], minzoom=b[100],
                 maxzoom=b[101])
        h["root"] = b[h["root_off"]:h["root_off"] + h["root_len"]]
        return h


def decompress(data, comp):
    return zlib.decompress(data, 47) if comp == 2 else data


def latest_build():
    """Protomaps keeps a week of daily builds; use the newest that exists."""
    for back in range(0, 10):
        d = time.strftime("%Y%m%d", time.gmtime(time.time() - back * 86400))
        url = BUILD_URL.format(date=d)
        try:
            req = urllib.request.Request(url, method="HEAD", headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=20) as r:
                if r.status == 200:
                    return url
        except Exception:
            continue
    raise IOError("couldn't find a Protomaps map build (no internet?)")


# ------------------------------------------------------------------ download
class Status:
    def __init__(self, path, name):
        self.path, self.d, self.t = path, {"name": name, "phase": "starting"}, 0

    def set(self, force=False, **kw):
        self.d.update(kw, updated=time.time())
        if force or time.time() - self.t > 1:
            self.t = time.time()
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump(self.d, f)
            os.replace(tmp, self.path)


def open_db(path):
    db = sqlite3.connect(path, timeout=30)
    db.executescript("""
        PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;
        CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
        CREATE TABLE IF NOT EXISTS entries(start INTEGER PRIMARY KEY, cnt INTEGER, off INTEGER, len INTEGER);
        CREATE TABLE IF NOT EXISTS blobs(off INTEGER PRIMARY KEY, data BLOB);
        CREATE INDEX IF NOT EXISTS entries_off ON entries(off);
    """)
    return db


def meta(db, key, default=None):
    r = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return json.loads(r[0]) if r else default


def set_meta(db, key, value):
    db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (key, json.dumps(value)))


def _wipe(out):
    for p in (out, out + "-wal", out + "-shm"):
        try:
            os.remove(p)
        except OSError:
            pass


def download(name, bbox, maxzoom, out, minzoom=0, _retry=True):
    import fcntl
    import signal
    st = Status(out + ".status", name)
    lock = open(out + ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:                          # another downloader already has this map: never run two on one file
        st.set(True, phase="error", msg="Another download of this map is still running")
        return
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))      # stop cleanly (the finally below closes the file)
    try:
        db = open_db(out)
        db.execute("SELECT COUNT(*) FROM meta").fetchone()
    except sqlite3.DatabaseError as e:       # damaged file (cut off at the wrong moment): keep nothing broken, start fresh
        if not _retry:
            st.set(True, phase="error", msg=f"Map file damaged: {e}")
            raise
        _wipe(out)
        st.set(True, phase="finding", msg="The partly downloaded map was damaged - starting it again")
        lock.close()
        return download(name, bbox, maxzoom, out, minzoom, False)
    try:
        url = meta(db, "url")
        if not url:
            st.set(True, phase="finding", msg="Finding the latest map build")
            url = latest_build()
            set_meta(db, "url", url)
            set_meta(db, "name", name)
            set_meta(db, "bbox", list(bbox))
            set_meta(db, "minzoom", minzoom)
            set_meta(db, "maxzoom", maxzoom)
            set_meta(db, "created", time.time())
            db.commit()
        rem = Remote(url)
        try:
            h = rem.header()
        except urllib.error.HTTPError as e:
            if e.code in (404, 410):  # build expired (they're kept ~a week): start again on a new one
                db.close()
                for p in (out, out + "-wal", out + "-shm"):
                    if os.path.exists(p):
                        os.remove(p)
                return download(name, bbox, maxzoom, out, minzoom)
            raise
        set_meta(db, "tcomp", h["tcomp"])
        if not meta(db, "indexed"):
            index(db, rem, h, bbox_ranges(bbox, minzoom, maxzoom), st)
            set_meta(db, "indexed", True)
            db.commit()
        fetch_tiles(db, rem, h, st, out)
        set_meta(db, "complete", True)
        db.commit()
        size = os.path.getsize(out)
        st.set(True, phase="done", msg="Ready", done_bytes=size, total_bytes=size)
    except sqlite3.DatabaseError as e:
        db.close()
        if _retry and ("malformed" in str(e).lower() or "not a database" in str(e).lower()):
            _wipe(out)
            lock.close()
            return download(name, bbox, maxzoom, out, minzoom, False)
        st.set(True, phase="error", msg=f"{type(e).__name__}: {e}")
        raise
    except Exception as e:
        st.set(True, phase="error", msg=f"{type(e).__name__}: {e}")
        raise
    finally:
        try:
            db.close()
        except Exception:
            pass


def index(db, rem, h, ranges, st):
    """Walk the archive's directories, keeping only entries inside our ranges."""
    starts = [a for a, b in ranges]

    def overlaps(a, b):  # does [a, b) touch any wanted range?
        i = bisect_right(starts, b - 1) - 1
        return i >= 0 and ranges[i][1] > a

    def clip(a, b):
        i = max(0, bisect_right(starts, a) - 1)
        while i < len(ranges) and ranges[i][0] < b:
            lo, hi = max(a, ranges[i][0]), min(b, ranges[i][1])
            if lo < hi:
                yield lo, hi
            i += 1

    db.execute("DELETE FROM entries")
    todo = [h["root"]]
    leaf_done = leaf_total = 0
    n_entries = 0
    while todo:
        raw = decompress(todo.pop(), h["icomp"])
        ids, runs, lens, offs = parse_directory(raw)
        rows, leaves = [], []
        for k in range(len(ids)):
            a = ids[k]
            if runs[k] == 0:  # leaf directory covering [a, next id)
                b = ids[k + 1] if k + 1 < len(ids) else 1 << 62
                if overlaps(a, b):
                    leaves.append((offs[k], lens[k]))
            else:
                for lo, hi in clip(a, a + runs[k]):
                    rows.append((lo, hi - lo, offs[k], lens[k]))
        if rows:
            db.executemany("INSERT OR REPLACE INTO entries VALUES (?,?,?,?)", rows)
            n_entries += len(rows)
        leaf_total += len(leaves)
        # fetch neighbouring leaves together
        leaves.sort()
        i = 0
        while i < len(leaves):
            j, start = i, leaves[i][0]
            end = leaves[i][0] + leaves[i][1]
            while j + 1 < len(leaves) and leaves[j + 1][0] - end < 256 * 1024 and leaves[j + 1][0] + \
                    leaves[j + 1][1] - start < 16 * 1024 * 1024:
                j += 1
                end = max(end, leaves[j][0] + leaves[j][1])
            blob = rem.get(h["leaf_off"] + start, end - start)
            for o, ln in leaves[i:j + 1]:
                todo.append(blob[o - start:o - start + ln])
            i = j + 1
            leaf_done = leaf_total - len(leaves) + i
            st.set(phase="measuring", msg=f"Measuring the area ({leaf_done}/{leaf_total} index blocks)",
                   tiles=n_entries)
        db.commit()
    total = db.execute("SELECT COALESCE(SUM(len),0) FROM (SELECT DISTINCT off, len FROM entries)").fetchone()[0]
    set_meta(db, "total_bytes", total)
    st.set(True, phase="measured", total_bytes=total, tiles=n_entries)


def fetch_tiles(db, rem, h, st, out):
    total = meta(db, "total_bytes", 0)
    have = db.execute("SELECT COALESCE(SUM(LENGTH(data)),0) FROM blobs").fetchone()[0]
    free = disk_free(os.path.dirname(os.path.abspath(out)))
    if total - have > free - 500_000_000:
        raise IOError(f"not enough space on the SD card: needs {fmt_bytes(total - have)}, "
                      f"{fmt_bytes(free)} free")
    t0, done0, last = time.time(), have, -1
    while True:
        rows = db.execute("""SELECT DISTINCT e.off, e.len FROM entries e
                             WHERE e.off > ? AND NOT EXISTS (SELECT 1 FROM blobs b WHERE b.off = e.off)
                             ORDER BY e.off LIMIT 4000""", (last,)).fetchall()
        if not rows:
            break
        i = 0
        while i < len(rows):
            j, start = i, rows[i][0]
            end = rows[i][0] + rows[i][1]
            while j + 1 < len(rows) and rows[j + 1][0] - end < 64 * 1024 and rows[j + 1][0] + rows[j + 1][1] - \
                    start < 8 * 1024 * 1024:
                j += 1
                end = max(end, rows[j][0] + rows[j][1])
            blob = rem.get(h["data_off"] + start, end - start)
            db.executemany("INSERT OR IGNORE INTO blobs VALUES (?, ?)",
                           [(o, blob[o - start:o - start + ln]) for o, ln in rows[i:j + 1]])
            have += sum(ln for o, ln in rows[i:j + 1])
            db.commit()
            el = max(1e-3, time.time() - t0)
            speed = (have - done0) / el
            st.set(phase="downloading", done_bytes=have, total_bytes=total, speed=speed,
                   eta=(total - have) / speed if speed > 0 else None,
                   msg=f"Downloading {fmt_bytes(have)} of {fmt_bytes(total)}")
            i = j + 1
        last = rows[-1][0]


def disk_free(path):
    s = os.statvfs(path)
    return s.f_bavail * s.f_frsize


def fmt_bytes(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1000 or unit == "TB":
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1000


# ------------------------------------------------------------------ reading
class MapFile:
    def __init__(self, path):
        self.path = path
        self.db = sqlite3.connect(path, check_same_thread=False, timeout=5)  # read only; WAL needs rw open
        self.name = meta(self.db, "name", os.path.basename(path))
        self.bbox = tuple(meta(self.db, "bbox", (-180, -85, 180, 85)))
        self.minzoom = meta(self.db, "minzoom", 0)
        self.maxzoom = meta(self.db, "maxzoom", 15)
        self.tcomp = meta(self.db, "tcomp", 2)
        self.complete = bool(meta(self.db, "complete", False))
        self.total = meta(self.db, "total_bytes", 0) or 0

    def covers(self, z, x, y):
        n = 1 << z
        w = x / n * 360 - 180
        e = (x + 1) / n * 360 - 180
        nl = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * y / n))))
        sl = math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * (y + 1) / n))))
        bw, bs, be, bn = self.bbox
        return not (e < bw or w > be or nl < bs or sl > bn)

    def tile(self, z, x, y):
        t = zxy_to_id(z, x, y)
        r = self.db.execute("SELECT start, cnt, off FROM entries WHERE start <= ? ORDER BY start DESC LIMIT 1",
                            (t,)).fetchone()
        if not r or t >= r[0] + r[1]:
            return None
        b = self.db.execute("SELECT data FROM blobs WHERE off = ?", (r[2],)).fetchone()
        return decompress(b[0], self.tcomp) if b else None


def map_files(folder):
    out = []
    for f in sorted(os.listdir(folder)) if os.path.isdir(folder) else []:
        if f.endswith(".mtmap"):
            try:
                out.append(MapFile(os.path.join(folder, f)))
            except Exception:
                pass
    # most detailed first
    out.sort(key=lambda m: -m.maxzoom)
    return out


def find_tile(files, z, x, y):
    """Vector tile bytes for z/x/y, plus (dz, sx, sy) when an ancestor tile is over-zoomed."""
    for mf in files:
        if not mf.covers(z, x, y):
            continue
        dz = max(0, z - mf.maxzoom)
        pz, px, py = z - dz, x >> dz, y >> dz
        data = mf.tile(pz, px, py)
        if data:
            return data, dz, x - (px << dz), y - (py << dz)
    return None


# ------------------------------------------------------------------ MVT decoding
def _fields(b, i=0, end=None):
    end = len(b) if end is None else end
    while i < end:
        key, i = _uvarint(b, i)
        f, wt = key >> 3, key & 7
        if wt == 0:
            v, i = _uvarint(b, i)
            yield f, wt, v
        elif wt == 2:
            ln, i = _uvarint(b, i)
            yield f, wt, (i, i + ln)
            i += ln
        elif wt == 1:
            yield f, wt, b[i:i + 8]
            i += 8
        elif wt == 5:
            yield f, wt, b[i:i + 4]
            i += 4
        else:
            raise ValueError("bad protobuf")


def _packed(b, a, e):
    out = []
    while a < e:
        v, a = _uvarint(b, a)
        out.append(v)
    return out


def _value(b, a, e):
    import struct
    for f, wt, v in _fields(b, a, e):
        if f == 1:
            return b[v[0]:v[1]].decode("utf-8", "ignore")
        if f == 2:
            return struct.unpack("<f", v)[0]
        if f == 3:
            return struct.unpack("<d", v)[0]
        if f in (4, 5):
            return v
        if f == 6:
            return (v >> 1) ^ -(v & 1)
        if f == 7:
            return bool(v)
    return None


def decode_tile(b, want=None, keep=None):
    """{layer: (extent, [(type, props, rings)])} - rings are lists of (x, y) in tile units."""
    layers = {}
    for f, wt, v in _fields(b):
        if f != 3:
            continue
        a, e = v
        name, extent, keys, vals, feats = None, 4096, [], [], []
        for lf, lwt, lv in _fields(b, a, e):
            if lf == 1:
                name = b[lv[0]:lv[1]].decode()
            elif lf == 5:
                extent = lv
            elif lf == 3:
                keys.append(b[lv[0]:lv[1]].decode())
            elif lf == 4:
                vals.append(_value(b, *lv))
            elif lf == 2:
                feats.append(lv)
        if want and name not in want:
            continue
        out = []
        for fa, fe in feats:
            ftype, tags, gspan = 0, [], None
            for ff, fwt, fv in _fields(b, fa, fe):
                if ff == 3:
                    ftype = fv
                elif ff == 2:
                    tags = _packed(b, *fv)
                elif ff == 4:
                    gspan = fv                      # decoded below, only if the feature is wanted
            props = {keys[tags[i]]: vals[tags[i + 1]] for i in range(0, len(tags) - 1, 2)
                     if tags[i] < len(keys) and tags[i + 1] < len(vals)}
            if keep is not None and not keep(name, props):
                continue                            # never drawn: skip the (slow) geometry decode
            out.append((ftype, props, _geometry(_packed(b, *gspan) if gspan else [])))
        layers[name] = (extent, out)
    return layers


def _geometry(g):
    rings, cur, x, y, i = [], None, 0, 0, 0
    n = len(g)
    while i < n:
        c = g[i]
        i += 1
        cmd, cnt = c & 7, c >> 3
        if cmd == 1 or cmd == 2:
            for _ in range(cnt):
                dx, dy = g[i], g[i + 1]
                i += 2
                x += (dx >> 1) ^ -(dx & 1)
                y += (dy >> 1) ^ -(dy & 1)
                if cmd == 1:
                    cur = [(x, y)]
                    rings.append(cur)
                else:
                    cur.append((x, y))
        elif cmd == 7 and cur:
            cur.append(cur[0])
    return rings


def _area(r):
    a = 0
    for i in range(len(r) - 1):
        a += r[i][0] * r[i + 1][1] - r[i + 1][0] * r[i][1]
    return a


# ------------------------------------------------------------------ drawing (dark theme)
WATER = (14, 30, 66)
EARTH = (26, 23, 52)
PARK = (26, 44, 50)
WOOD = (24, 38, 46)
BUILDING = (46, 40, 84)
RIVER = (36, 68, 128)
BORDER = (130, 100, 190)
ROAD = {"highway": ((196, 120, 255), 3.2), "major_road": ((150, 118, 222), 2.2),
        "minor_road": ((88, 82, 146), 1.3), "path": ((70, 66, 112), 0.8), "other": ((70, 66, 112), 0.8)}
PARK_KINDS = {"park", "national_park", "nature_reserve", "protected_area", "golf_course", "garden", "recreation_ground",
              "playground", "pitch", "cemetery", "grass", "meadow", "village_green"}
WOOD_KINDS = {"forest", "wood", "scrub", "wetland"}


POI_KINDS = {"aerodrome": ("airport", 5, 9), "hospital": ("poi", 20, 13), "university": ("poi", 22, 13), "college": ("poi", 24, 14),
             "stadium": ("poi", 26, 13), "zoo": ("poi", 26, 13), "peak": ("peak", 25, 11), "volcano": ("peak", 25, 10),
             "national_park": ("park", 35, 9), "park": ("park", 40, 12), "nature_reserve": ("park", 38, 12),
             "military": ("poi", 30, 11)}


def _extra_labels(layers, z, size, scale_t, sx, sy):
    """Road numbers / street names, water names and landmarks for the Classic map: [(text, x, y, kind, rank)]."""
    out = []
    c0 = size / 2.0

    def at(extent, p):
        k = size * scale_t / extent
        return p[0] * k - sx * size, p[1] * k - sy * size

    def best(extent, rings):
        # the point of the line that is inside this tile and closest to its middle
        pick, bd = None, 1e18
        for r in rings:
            step = max(1, len(r) // 40)
            for p in r[::step]:
                x, y = at(extent, p)
                if 6 <= x < size - 6 and 6 <= y < size - 6:
                    d = (x - c0) ** 2 + (y - c0) ** 2
                    if d < bd:
                        pick, bd = (x, y), d
        return pick

    if "roads" in layers:
        extent, feats = layers["roads"]
        seen = set()
        for ftype, props, rings in feats:
            if ftype != 2 or not rings:
                continue
            kind = props.get("kind")
            ref, name = props.get("ref"), props.get("name")
            if kind in ("highway", "major_road") and ref and z >= 7:
                txt, k2, rank = ref.split(";")[0].strip().replace(" ", "-"), "ref", 5 if kind == "highway" else 12
            elif name and ((kind == "highway" and z >= 12) or (kind == "major_road" and z >= 13) or (kind == "minor_road" and z >= 15)):
                txt, k2, rank = name, "street", {"highway": 10, "major_road": 20}.get(kind, 30)
            else:
                continue
            if not txt or txt in seen:
                continue
            p = best(extent, rings)
            if p:
                seen.add(txt)
                out.append((txt, p[0], p[1], k2, rank))
    if "water" in layers:
        extent, feats = layers["water"]
        seen = set()
        for ftype, props, rings in feats:
            name, kind = props.get("name"), props.get("kind", "")
            if not name or name in seen or not rings:
                continue
            if kind in ("river", "lake", "ocean", "bay", "sea", "reservoir") and z < (8 if kind != "river" else 10):
                continue
            if kind not in ("river", "lake", "ocean", "bay", "sea", "reservoir") and z < 13:
                continue
            if ftype == 3:
                pts = [at(extent, p) for p in max(rings, key=len)]
                xs, ys = [q[0] for q in pts], [q[1] for q in pts]
                p = ((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2)
                if not (6 <= p[0] < size - 6 and 6 <= p[1] < size - 6):
                    continue
            else:
                p = best(extent, rings)
                if not p:
                    continue
            seen.add(name)
            out.append((name, p[0], p[1], "water", 15))
    if "pois" in layers:
        extent, feats = layers["pois"]
        for ftype, props, rings in feats:
            name, kind = props.get("name"), props.get("kind")
            info = POI_KINDS.get(kind)
            if ftype != 1 or not name or not rings or not info or z < info[2]:
                continue
            x, y = at(extent, rings[0][0])
            if 0 <= x < size and 0 <= y < size:
                out.append((name, x, y, info[0], info[1]))
    return out


def render(data, z, dz=0, sx=0, sy=0, size=256, ss=2, extra=False):
    """Draw a vector tile. Returns (RGB bytes size*size*3, labels [(text, x, y, kind, rank)]).
    extra=True (Classic) also returns road numbers and street names, water names and landmarks as labels."""
    import pygame
    S = size * ss
    scale_t = (1 << dz)
    canvas = pygame.Surface((S, S))
    canvas.fill(WATER)
    def keep(layer, p):                                  # features that would never be drawn or labelled at this zoom
        k = p.get("kind")
        if layer in ("landuse", "landcover"):
            return k in WOOD_KINDS or k in PARK_KINDS
        if layer == "roads":
            return k in ("highway", "major_road") or (k == "minor_road" and z >= 12) or (k in ("path", "other") and z >= 15)
        return True
    layers = decode_tile(data, want={"earth", "water", "landuse", "landcover", "roads", "boundaries", "places"} |
                         ({"buildings"} if z >= 14 else set()) | ({"pois"} if extra else set()), keep=keep)

    def tx(extent):
        k = S * scale_t / extent
        ox, oy = sx * S, sy * S
        return lambda p: (p[0] * k - ox, p[1] * k - oy)

    def polys(layer, color, pred=None):
        if layer not in layers:
            return
        extent, feats = layers[layer]
        t = tx(extent)
        surf = pygame.Surface((S, S))
        surf.fill((0, 0, 1))
        surf.set_colorkey((0, 0, 1))
        drew = False
        for ftype, props, rings in feats:
            if ftype != 3 or (pred and not pred(props)):
                continue
            c = color(props) if callable(color) else color
            for r in rings:
                if len(r) < 3:
                    continue
                pts = [t(p) for p in r]
                hole = _area(r) < 0
                pygame.draw.polygon(surf, (0, 0, 1) if hole else c, pts)
                drew = True
        if drew:
            canvas.blit(surf, (0, 0))

    def lines(layer, style, pred=None, minz=0):
        if layer not in layers or z < minz:
            return
        extent, feats = layers[layer]
        t = tx(extent)
        for ftype, props, rings in feats:
            if ftype != 2 or (pred and not pred(props)):
                continue
            st = style(props)
            if not st:
                continue
            col, w = st
            wpx = max(1, int(round(w * ss * (1.0 if z >= 13 else 0.75) * (1 + 0.5 * min(dz, 3)))))
            for r in rings:
                if len(r) >= 2:
                    pygame.draw.lines(canvas, col, False, [t(p) for p in r], wpx)

    polys("earth", EARTH)
    polys("landcover", lambda p: WOOD if p.get("kind") in WOOD_KINDS else PARK,
          lambda p: p.get("kind") in WOOD_KINDS or p.get("kind") in PARK_KINDS)
    polys("landuse", lambda p: WOOD if p.get("kind") in WOOD_KINDS else PARK,
          lambda p: p.get("kind") in PARK_KINDS or p.get("kind") in WOOD_KINDS)
    polys("water", WATER)
    lines("water", lambda p: (RIVER, 1.6 if p.get("kind") == "river" else 0.9), minz=8)
    if z >= 14:
        polys("buildings", BUILDING)
    lines("boundaries", lambda p: (BORDER, 1.6) if p.get("kind") == "country" else
          ((BORDER[0] * 3 // 4, BORDER[1] * 3 // 4, BORDER[2] * 3 // 4), 1.0) if p.get("kind") == "region" else None)

    def road_style(p):
        k = p.get("kind")
        if k == "highway" or (k == "major_road" and z >= 8) or (k == "minor_road" and z >= 12) or \
                (k in ("path", "other") and z >= 15):
            return ROAD.get(k)
        return None
    if "roads" in layers:  # small roads first so big ones draw on top
        order = {"path": 0, "other": 0, "minor_road": 1, "major_road": 2, "highway": 3}
        ext, feats = layers["roads"]
        layers["roads"] = (ext, sorted(feats, key=lambda f: order.get(f[1].get("kind"), 0)))
    lines("roads", road_style)

    labels = []
    if "places" in layers:
        extent, feats = layers["places"]
        k = size * scale_t / extent
        for ftype, props, rings in feats:
            name = props.get("name")
            kind = props.get("kind", "")
            if ftype != 1 or not name or not rings:
                continue
            mz = props.get("min_zoom")
            if isinstance(mz, (int, float)) and z < mz:
                continue
            if kind == "neighbourhood" and z < 13:
                continue
            x, y = rings[0][0]
            px, py = x * k - sx * size, y * k - sy * size
            if 0 <= px < size and 0 <= py < size:
                rank = {"country": 0, "region": 1, "locality": 2}.get(kind, 3)
                pr = props.get("population_rank")
                labels.append((name, px, py, kind, rank * 100 - (pr if isinstance(pr, (int, float)) else 0)))
    if extra:
        labels += _extra_labels(layers, z, size, scale_t, sx, sy)
    out = pygame.transform.smoothscale(canvas, (size, size)) if ss > 1 else canvas
    return pygame.image.tobytes(out, "RGB"), labels


# worker-process entry (the dashboard renders in a separate process so drawing never stalls the screen)
_FILES = None
_FILES_T = 0


def render_job(folder, z, x, y):
    global _FILES, _FILES_T
    os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
    try:
        mt = max([os.path.getmtime(os.path.join(folder, f)) for f in os.listdir(folder)] + [0])
    except OSError:
        mt = 0
    if _FILES is None or mt > _FILES_T:
        _FILES, _FILES_T = map_files(folder), mt
    hit = find_tile(_FILES, z, x, y)
    if not hit:
        return None
    data, dz, sx, sy = hit
    return render(data, z, dz, sx, sy)


# ------------------------------------------------------------------ command line
def serve(folder):
    """Render worker: reads "z x y" lines on stdin; for each, writes one JSON line
    {"k": [z, x, y], "n": bytes, "labels": [...]} followed by n bytes of 256x256 RGB (n = 0: no tile)."""
    out = sys.stdout.buffer
    for line in sys.stdin:
        try:
            z, x, y = (int(v) for v in line.split())
        except ValueError:
            continue
        try:
            res = render_job(folder, z, x, y)
        except Exception as e:  # a bad tile must not kill the worker
            print(f"render {z}/{x}/{y}: {e!r}", file=sys.stderr)
            res = None
        rgb, labels = res if res else (b"", [])
        out.write(json.dumps({"k": [z, x, y], "n": len(rgb), "labels": labels}).encode() + b"\n")
        out.write(rgb)
        out.flush()


LOOK_PALETTES = {       # tile colours for the Classic screen: light, dark, red night
    "light": ((128, 160, 255), (232, 232, 216), (176, 224, 160), (144, 200, 136), (200, 200, 190), (96, 128, 255), (128, 0, 128),
              {"highway": ((255, 128, 0), 2.2), "major_road": ((200, 100, 0), 1.6), "minor_road": ((140, 140, 140), 1.0),
               "path": ((170, 170, 170), 0.8), "other": ((170, 170, 170), 0.8)}),
    "dark": ((24, 40, 80), (40, 42, 48), (36, 58, 44), (32, 52, 40), (58, 60, 68), (60, 90, 170), (150, 70, 150),
             {"highway": ((230, 120, 20), 2.2), "major_road": ((180, 100, 30), 1.6), "minor_road": ((110, 112, 120), 1.0),
              "path": ((90, 92, 100), 0.8), "other": ((90, 92, 100), 0.8)}),
    "red": ((30, 0, 0), (10, 0, 0), (22, 0, 0), (18, 0, 0), (44, 0, 0), (120, 0, 0), (170, 0, 0),
            {"highway": ((255, 60, 60), 2.2), "major_road": ((200, 40, 40), 1.6), "minor_road": ((120, 0, 0), 1.0),
             "path": ((90, 0, 0), 0.8), "other": ((90, 0, 0), 0.8)}),
}


def set_look(look):
    global WATER, EARTH, PARK, WOOD, BUILDING, RIVER, BORDER, ROAD
    WATER, EARTH, PARK, WOOD, BUILDING, RIVER, BORDER, ROAD = LOOK_PALETTES.get(look, LOOK_PALETTES["light"])


CACHE_MAX = 200 * 1024 * 1024        # Classic's drawn-tile cache on the card


def tilework(folder):
    """Classic's tile worker (a separate process, so tile drawing uses another CPU core and never stalls the screen).
    stdin lines "look z x y"; reply: a line with the byte count n, then n bytes of 256x256 RGB (n = 0: no tile)."""
    os.environ["PYGAME_HIDE_SUPPORT_PROMPT"] = "1"      # pygame's banner would corrupt our stdout
    os.environ.setdefault("SDL_VIDEODRIVER", "dummy")
    try:
        os.nice(10)
    except OSError:
        pass
    import shutil
    import struct
    import zlib
    out = sys.stdout.buffer
    files, files_t, cur = None, -1, None
    cdir = os.path.join(os.path.dirname(os.path.abspath(folder)), "tilecache")      # drawn tiles kept on the card
    writes = [0]

    def cache_sig(fl):
        return ",".join(sorted("%s:%s:%d" % (f.name, f.maxzoom, f.complete) for f in fl))

    def trim():
        try:
            ents, tot = [], 0
            for dp, _dn, fn in os.walk(cdir):
                for n in fn:
                    if n.endswith(".t"):
                        p = os.path.join(dp, n)
                        st = os.stat(p)
                        ents.append((st.st_mtime, st.st_size, p))
                        tot += st.st_size
            if tot > CACHE_MAX:
                ents.sort()
                for _mt, sz, p in ents:
                    os.remove(p)
                    tot -= sz
                    if tot < CACHE_MAX * 0.8:
                        break
        except OSError:
            pass
    trim()
    for line in sys.stdin:
        rgb, lab = b"", b"[]"
        try:
            look, z, x, y = line.split()
            if look != cur:
                set_look(look)
                cur = look
            try:
                mt = max([os.path.getmtime(os.path.join(folder, f)) for f in os.listdir(folder)] + [0])
            except OSError:
                mt = 0
            if files is None or mt > files_t:
                files, files_t = map_files(folder), mt
                sg = cache_sig(files)                       # a new, removed or finished map: the saved tiles may be stale
                try:
                    with open(os.path.join(cdir, "SIG")) as f:
                        same = f.read() == sg
                except OSError:
                    same = False
                if not same:
                    try:
                        shutil.rmtree(cdir, ignore_errors=True)
                        os.makedirs(cdir, exist_ok=True)
                        with open(os.path.join(cdir, "SIG"), "w") as f:
                            f.write(sg)
                    except OSError:
                        pass                                # card not writable: just no cache
            cp = os.path.join(cdir, look, z, x, y + ".t")
            try:
                with open(cp, "rb") as f:                   # already drawn before (also across restarts)
                    blob = f.read()
                ll = struct.unpack("<I", blob[:4])[0]
                lab = blob[4:4 + ll]
                rgb = zlib.decompress(blob[4 + ll:])
            except (OSError, struct.error, zlib.error):
                hit = find_tile(files, int(z), int(x), int(y))
                if hit:
                    data, dz, sx, sy = hit
                    rgb, labs = render(data, int(z), dz, sx, sy, size=256, ss=1, extra=True)
                    lab = json.dumps(labs).encode()
                    if dz == 0:                             # (overzoomed tiles may be replaced by a later download)
                        try:
                            os.makedirs(os.path.dirname(cp), exist_ok=True)
                            with open(cp + ".tmp", "wb") as f:
                                f.write(struct.pack("<I", len(lab)) + lab + zlib.compress(rgb, 1))
                            os.replace(cp + ".tmp", cp)
                            writes[0] += 1
                            if writes[0] % 300 == 0:
                                trim()
                        except OSError:
                            pass
        except Exception as e:
            print("tilework %r: %r" % (line.strip(), e), file=sys.stderr)
            rgb, lab = b"", b"[]"
        out.write(b"%d %d\n" % (len(rgb), len(lab)))
        out.write(rgb)
        out.write(lab)
        out.flush()


def main():
    import argparse
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd")
    d = sub.add_parser("download")
    d.add_argument("--name", required=True)
    d.add_argument("--bbox", required=True)
    d.add_argument("--maxzoom", type=int, default=15)
    d.add_argument("--minzoom", type=int, default=0)
    d.add_argument("--out", required=True)
    i = sub.add_parser("info")
    i.add_argument("path")
    v = sub.add_parser("serve")
    v.add_argument("folder")
    t = sub.add_parser("tilework")
    t.add_argument("folder")
    a = ap.parse_args()
    if a.cmd == "download":
        bbox = tuple(float(v) for v in a.bbox.split(","))
        download(a.name, bbox, a.maxzoom, a.out, a.minzoom)
    elif a.cmd == "serve":
        serve(a.folder)
    elif a.cmd == "tilework":
        tilework(a.folder)
    elif a.cmd == "info":
        db = open_db(a.path)
        print({k: meta(db, k) for k in ("name", "bbox", "maxzoom", "url", "total_bytes", "complete")},
              db.execute("SELECT COUNT(*) FROM entries").fetchone()[0], "entries,",
              db.execute("SELECT COUNT(*) FROM blobs").fetchone()[0], "blobs")
    else:
        ap.print_help()


if __name__ == "__main__":
    main()

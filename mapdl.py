"""Offline-map download queue, shared by the dashboard (meshdash.py) and Classic (meshlite.py).
One download runs at a time as a separate process (mapdata.py download)."""
import json
import os
import subprocess
import sys
import time

import meshterm as core
import mapdata
from meshterm import log


class MapDownloads:
    """Queue of region downloads; one runs at a time as a separate process (mapdata.py download)."""

    def __init__(self, folder):
        self.folder = folder
        os.makedirs(folder, exist_ok=True)
        self.qpath = os.path.join(folder, "queue.json")
        self.proc, self.cur = None, None
        self._list, self._list_t = [], 0.0
        try:
            with open(self.qpath) as f:
                self.queue = json.load(f)
        except (OSError, ValueError):
            self.queue = []

    def save(self):
        tmp = self.qpath + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.queue, f)
        os.replace(tmp, self.qpath)

    def path_for(self, name, mz):
        slug = "".join(ch.lower() if ch.isalnum() else "-" for ch in name).strip("-")
        while "--" in slug:
            slug = slug.replace("--", "-")
        return os.path.join(self.folder, f"{slug[:48]}-z{mz}.mtmap")

    def add(self, name, bbox, mz):
        path = self.path_for(name, mz)
        if any(j["path"] == path for j in self.queue) or (os.path.exists(path) and self.status(path).get("phase") == "done"):
            return f"{name} is already on the list"
        world = self.path_for(mapdata.WORLD[0], mapdata.WORLD[2])
        if not os.path.exists(world) and not any(j["path"] == world for j in self.queue):
            self.queue.append({"name": mapdata.WORLD[0], "bbox": list(mapdata.WORLD[1]), "maxzoom": mapdata.WORLD[2],
                               "path": world, "paused": False})
        self.queue.append({"name": name, "bbox": list(bbox), "maxzoom": mz, "path": path, "paused": False})
        self.save()
        self.tick()
        return f"Added {name} - downloading in the background"

    def _start(self, job):
        cmd = [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "mapdata.py"), "download",
               "--name", job["name"], "--bbox=" + ",".join(str(v) for v in job["bbox"]),
               "--maxzoom", str(job["maxzoom"]), "--out", job["path"]]
        try:
            os.remove(job["path"] + ".status")
        except OSError:
            pass
        self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, start_new_session=True)
        self.cur = job
        log(f"map download started: {job['name']} z{job['maxzoom']}")

    def tick(self):
        """Called about once a second. Returns True when something changed."""
        changed = False
        if self.proc is not None and self.proc.poll() is not None:
            st = self.status(self.cur["path"])
            if st.get("phase") == "done":
                self.queue = [j for j in self.queue if j["path"] != self.cur["path"]]
                log(f"map download finished: {self.cur['name']}")
            elif not self.cur.get("paused"):
                for j in self.queue:
                    if j["path"] == self.cur["path"]:
                        j["paused"], j["error"] = True, st.get("msg", "stopped")
                log(f"map download stopped: {self.cur['name']}: {st.get('msg')}")
            self.proc, self.cur = None, None
            self.save()
            changed = True
        if self.proc is not None and core.offline_mode():       # offline mode: stop downloading
            self.pause(self.cur["path"])
            changed = True
        if self.proc is None and not core.offline_mode():
            nxt = next((j for j in self.queue if not j.get("paused")), None)
            if nxt:
                self._start(nxt)
                changed = True
        return changed or self.proc is not None

    def stop_for_update(self):
        """Stop the running download cleanly before MeshTerm restarts for an update. It is NOT marked paused,
        so it carries on by itself after the restart."""
        if self.proc is not None:
            try:
                self.proc.terminate()
                self.proc.wait(15)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
            log("map download stopped cleanly for the update; it resumes after the restart")
        self.proc, self.cur = None, None

    def pause(self, path):
        for j in self.queue:
            if j["path"] == path:
                j["paused"] = True
        if self.cur and self.cur["path"] == path and self.proc:
            self.proc.terminate()
        self.save()

    def resume(self, path):
        for j in self.queue:
            if j["path"] == path:
                j["paused"], j["error"] = False, None
        if not any(j["path"] == path for j in self.queue) and os.path.exists(path):
            info = self._info(path)
            self.queue.append({"name": info["name"], "bbox": info["bbox"], "maxzoom": info["maxzoom"],
                               "path": path, "paused": False})
        self.save()
        self.tick()

    def delete(self, path):
        if self.cur and self.cur["path"] == path and self.proc:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except Exception:
                pass
            self.proc, self.cur = None, None
        self.queue = [j for j in self.queue if j["path"] != path]
        self.save()
        for ext in ("", "-wal", "-shm", ".status", ".status.tmp", ".lock"):
            try:
                os.remove(path + ext)
            except OSError:
                pass
        self._list_t = 0

    def status(self, path):
        try:
            with open(path + ".status") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def _info(self, path):
        try:
            mf = mapdata.MapFile(path)
            return {"name": mf.name, "bbox": list(mf.bbox), "maxzoom": mf.maxzoom, "complete": mf.complete}
        except Exception:
            return {"name": os.path.basename(path), "bbox": [-180, -85, 180, 85], "maxzoom": 0, "complete": False}

    def disk(self):
        st = os.statvfs(self.folder)
        return st.f_bavail * st.f_frsize, st.f_blocks * st.f_frsize

    def listing(self):
        if time.time() - self._list_t < 1.0:
            return self._list
        self._list_t = time.time()
        rows, seen = [], set()
        detail = {z: d.split(" (")[0] for z, d in mapdata.DETAILS}
        detail[mapdata.WORLD[2]] = "Overview"
        queued = {j["path"]: j for j in self.queue}
        files = sorted(f for f in os.listdir(self.folder) if f.endswith(".mtmap"))
        for f in files:
            path = os.path.join(self.folder, f)
            seen.add(path)
            j = queued.get(path)
            info = self._info(path) if not j else {"name": j["name"], "maxzoom": j["maxzoom"], "complete": False}
            size = sum(os.path.getsize(path + x) for x in ("", "-wal") if os.path.exists(path + x))
            row = {"path": path, "name": info["name"], "size": size,
                   "detail": f"{detail.get(info['maxzoom'], 'zoom ' + str(info['maxzoom']))}  ·  {mapdata.fmt_bytes(size)} on card"}
            if j:
                st = self.status(path) if (self.cur and self.cur["path"] == path) else {}
                running = bool(self.cur and self.cur["path"] == path)
                tot, done = st.get("total_bytes"), st.get("done_bytes")
                row["pct"] = 100.0 * done / tot if tot and done is not None else (0 if running else None)
                row["state"] = st.get("phase", "queued") if running else ("error" if j.get("error") else "paused" if j.get("paused") else "queued")
                msg = st.get("msg") or ("Waiting" if not running else "Starting")
                if running and st.get("speed") and st.get("eta"):
                    msg += f"  ·  {mapdata.fmt_bytes(st['speed'])}/s  ·  {self.eta(st['eta'])} left"
                if j.get("error"):
                    msg = "Stopped: " + str(j["error"])[:120]
                elif j.get("paused") and not running:
                    msg = "Paused"
                row["msg"] = msg
            else:
                row["state"] = "done" if info.get("complete") else "paused"
                if not info.get("complete"):
                    row["msg"], row["pct"] = "Incomplete - press Resume", None
            rows.append(row)
        for j in self.queue:
            if j["path"] not in seen:
                rows.append({"path": j["path"], "name": j["name"], "size": 0, "state": "queued", "pct": None,
                             "detail": detail.get(j["maxzoom"], ""), "msg": "Paused" if j.get("paused") else "Waiting"})
        self._list = rows
        return rows

    @staticmethod
    def eta(sec):
        sec = int(sec)
        return f"{sec // 3600}h {sec % 3600 // 60:02d}m" if sec >= 3600 else f"{max(1, sec // 60)} min"

    def active(self):
        if not self.cur:
            return None
        st = self.status(self.cur["path"])
        tot, done = st.get("total_bytes"), st.get("done_bytes")
        return {"name": self.cur["name"], "pct": 100.0 * done / tot if tot and done is not None else None}

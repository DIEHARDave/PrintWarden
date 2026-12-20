"""The timelapse folder: free space, where it really lives (inside the container,
a Docker volume, or a folder from outside), the files in it for the Files page,
deleting the oldest videos to make room, and the low-space alert."""

import asyncio
import json
import logging
import os
import re
import shutil
import time
from pathlib import Path

from aiohttp import web

log = logging.getLogger("storage")
GB = 1024 ** 3
CHECK_EVERY = 600          # seconds between free-space checks
VIDEO_EXT = {".mp4", ".mkv", ".webm", ".mov"}
# What the Files page may open in the browser; anything else downloads.
SHOW_TYPES = {".mp4": "video/mp4", ".webm": "video/webm", ".mkv": "video/x-matroska",
              ".mov": "video/quicktime", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
              ".png": "image/png"}
NAME_RE = re.compile(r"^[^/\\\x00]{1,255}$")
# A video's picture: render's preview (<name>.jpg) or a U1's cover (<name>_cover.jpg)
PREVIEW_SUFFIXES = (".jpg", "_cover.jpg")
REMOVED_MAX = 5000


def previews(stem: str) -> list[str]:
    return [stem + s for s in PREVIEW_SUFFIXES]


class Removed:
    """Files deleted here (Files page or overwrite oldest), so Copy videos doesn't
    copy them from the printer again. Kept in <data>/removed.json, newest last."""

    def __init__(self, path: Path):
        self.path = Path(path)
        try:
            self.items = list(json.loads(self.path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            self.items = []
        self.keys = set(self.items)

    def add(self, folder: str, name: str) -> None:
        key = f"{folder}/{name}"
        if key in self.keys:
            return
        self.items.append(key)
        self.items = self.items[-REMOVED_MAX:]
        self.keys = set(self.items)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.items), encoding="utf-8")
            tmp.replace(self.path)
        except OSError as e:
            log.warning("could not save %s: %s", self.path, e)

    def __contains__(self, key: tuple[str, str]) -> bool:
        return f"{key[0]}/{key[1]}" in self.keys


def in_docker() -> bool:
    return Path("/.dockerenv").exists() or os.environ.get("PRINTWARDEN_DOCKER") == "1"


def disk(path: Path) -> dict | None:
    """Total, used and free bytes of the disk path is on (or would be on)."""
    p = Path(path)
    while not p.exists() and p != p.parent:
        p = p.parent
    try:
        u = shutil.disk_usage(p)
    except OSError:
        return None
    return {"total": u.total, "used": u.used, "free": u.free}


def _unescape(s: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), s)


def where(path: Path, mountinfo: str | None = None) -> dict:
    """Where the folder's files really are. kind:
    "native"    not in a container: an ordinary folder on this machine
    "container" in the container's own layer: lost when the container is rebuilt
    "volume"    a Docker volume: on the Docker host's disk (on Windows and Mac,
                inside Docker Desktop's virtual disk)
    "mounted"   a folder or share from outside the container"""
    if mountinfo is None:
        if not in_docker():
            return {"kind": "native"}
        try:
            mountinfo = Path("/proc/self/mountinfo").read_text()
        except OSError:
            return {"kind": "unknown"}
    target = os.path.abspath(path)
    best = None
    for line in mountinfo.splitlines():
        parts = line.split()
        if len(parts) < 10 or "-" not in parts:
            continue
        dash = parts.index("-")
        root, point = _unescape(parts[3]), _unescape(parts[4])
        fstype, source = parts[dash + 1], _unescape(parts[dash + 2])
        if target == point or target.startswith(point.rstrip("/") + "/"):
            if best is None or len(point) > len(best[1]):
                best = (root, point, fstype, source)
    if best is None:
        return {"kind": "unknown"}
    root, point, fstype, source = best
    info = {"mount": point, "fstype": fstype}
    if point == "/":
        info["kind"] = "container"
    elif re.search(r"/volumes/[^/]+/_data", root) or re.search(r"/volumes/[^/]+/_data", source):
        info["kind"] = "volume"
    else:
        info["kind"] = "mounted"
    return info


def scan(output_dir: Path) -> list[dict]:
    """The timelapse folder: one entry per printer folder, with its files.
    Videos carry their preview picture (same name, .jpg) as "preview"."""
    out = []
    base = Path(output_dir)
    try:
        folders = sorted((d for d in base.iterdir() if d.is_dir() and not d.is_symlink()),
                         key=lambda d: d.name.lower())
    except OSError:
        return out
    for d in folders:
        files = []
        try:
            entries = list(d.iterdir())
        except OSError:
            continue
        names = {e.name for e in entries}
        attached = {pv for e in entries if e.suffix.lower() in VIDEO_EXT for pv in previews(e.stem)}
        for e in entries:
            if e.name.startswith(".") or e.name.endswith(".part") or e.is_symlink() or not e.is_file():
                continue
            ext = e.suffix.lower()
            # A video's preview picture is listed with the video, not on its own
            if e.name in attached:
                continue
            try:
                st = e.stat()
            except OSError:
                continue
            f = {"name": e.name, "size": st.st_size, "mtime": int(st.st_mtime),
                 "kind": "video" if ext in VIDEO_EXT else "picture" if ext in SHOW_TYPES else "other"}
            if f["kind"] == "video":
                for pv in previews(e.stem):
                    if pv in names:
                        f.setdefault("preview", pv)
                        try:
                            f["size"] += (d / pv).stat().st_size
                        except OSError:
                            pass
            files.append(f)
        files.sort(key=lambda f: f["mtime"], reverse=True)
        out.append({"name": d.name, "files": files, "size": sum(f["size"] for f in files)})
    return out


def file_path(output_dir: Path, folder: str, name: str) -> Path:
    """A file in a printer folder, refusing anything that leaves the timelapse folder."""
    if not NAME_RE.match(folder or "") or not NAME_RE.match(name or "") \
            or folder in (".", "..") or name in (".", "..") or name.startswith("."):
        raise web.HTTPBadRequest(text="bad file name")
    base = Path(os.path.realpath(output_dir))
    path = Path(output_dir) / folder / name
    if path.is_symlink() or not Path(os.path.realpath(path)).is_relative_to(base):
        raise web.HTTPBadRequest(text="bad file name")
    return path


def remove(output_dir: Path, folder: str, name: str, removed: "Removed | None" = None) -> int:
    """Delete a file (and a video's preview picture). Returns the bytes freed."""
    path = file_path(output_dir, folder, name)
    freed = 0
    paths = [path]
    if path.suffix.lower() in VIDEO_EXT:
        paths += [path.with_name(pv) for pv in previews(path.stem)]
    for p in paths:
        try:
            size = p.stat().st_size
            p.unlink()
            freed += size
        except FileNotFoundError:
            continue
        if removed is not None:
            removed.add(folder, p.name)
    return freed


def prune_plan(folders: list[dict], free: int, low: int, cap: int, keep_newest: int,
               keep: set[tuple[str, str]] = frozenset()) -> list[tuple[str, dict]]:
    """Which videos to delete, oldest first: until free space is back above low
    (0 = no free-space target) and the videos take no more than cap (0 = no cap).
    Each printer's keep_newest newest videos, and the files in keep, stay."""
    total = sum(f["size"] for d in folders for f in d["files"] if f["kind"] == "video")
    candidates = []
    for d in folders:
        vids = [f for f in d["files"] if f["kind"] == "video"]
        vids.sort(key=lambda f: f["mtime"], reverse=True)
        for f in vids[keep_newest:]:
            if (d["name"], f["name"]) not in keep:
                candidates.append((d["name"], f))
    candidates.sort(key=lambda c: c[1]["mtime"])
    plan = []
    for folder, f in candidates:
        if not ((low and free < low) or (cap and total > cap)):
            break
        plan.append((folder, f))
        free += f["size"]
        total -= f["size"]
    return plan


class Storage:
    """Free-space checks (every CHECK_EVERY seconds and after each saved video),
    overwrite-oldest and the low-space alert."""

    def __init__(self, cfg, notifier):
        self.cfg = cfg
        self.notifier = notifier
        self.removed = Removed(Path(cfg.state_file).with_name("removed.json"))
        self.low = False            # alerted, not yet back above the threshold
        self.last: dict = {}        # the newest check, for the page
        self.lock = asyncio.Lock()
        self.wake = asyncio.Event()

    def saved(self, path: Path) -> None:
        """A video was just saved: check soon, without deleting that one."""
        self.just_saved = (path.parent.name, path.name)
        self.wake.set()

    async def run(self) -> None:
        while True:
            try:
                await self.check()
            except Exception:
                log.exception("storage check failed")
            try:
                await asyncio.wait_for(self.wake.wait(), CHECK_EVERY)
            except asyncio.TimeoutError:
                pass
            self.wake.clear()

    async def check(self) -> dict:
        async with self.lock:
            st = self.cfg.storage
            out = Path(self.cfg.output_dir)
            keep = {getattr(self, "just_saved", ("", ""))}
            low = int(st.low_space_gb * GB)
            cap = int(st.max_gb * GB)
            freed, deleted = 0, []
            if st.overwrite_oldest and (low or cap):
                folders = await asyncio.to_thread(scan, out)
                d = disk(out)
                if d is not None:
                    plan = prune_plan(folders, d["free"], low, cap, max(0, st.keep_newest), keep)
                    for folder, f in plan:
                        try:
                            freed += await asyncio.to_thread(remove, out, folder, f["name"], self.removed)
                            deleted.append(f"{folder}/{f['name']}")
                        except (OSError, web.HTTPException) as e:
                            log.warning("could not delete %s/%s: %s", folder, f["name"], e)
            d = disk(out)
            self.last = {"at": int(time.time()), "disk": d, "low": False}
            if deleted:
                log.info("deleted %d old timelapse(s), %.1f GB, to make room", len(deleted), freed / GB)
                await self._send("Old timelapses deleted",
                                 f"Deleted the {len(deleted)} oldest timelapse(s) ({freed / GB:.1f} GB) "
                                 f"in {out} to make room: " + ", ".join(deleted[:10])
                                 + (" …" if len(deleted) > 10 else ""), 0x3D8BE8)
            if d is not None and low:
                if d["free"] < low:
                    self.last["low"] = True
                    if not self.low:
                        self.low = True
                        extra = ("" if st.overwrite_oldest else
                                 " Delete old timelapses in Pegboard's Timelapses tab, or turn on "
                                 "Overwrite oldest in Settings.")
                        await self._send("Low on space for timelapses",
                                         f"{d['free'] / GB:.1f} GB free of {d['total'] / GB:.0f} GB "
                                         f"where the timelapses go ({out}).{extra}", 0xE3A13B)
                elif d["free"] > low * 1.1:
                    self.low = False
            return self.last

    async def _send(self, title: str, text: str, color: int) -> None:
        try:
            await self.notifier.send(None, title, text, color, None, console=False)
        except Exception as e:
            log.warning("storage alert failed: %s", e)


# --- web ---------------------------------------------------------------------

def _guard(request: web.Request) -> None:
    """Changes only from this server's own pages: a JSON body (other sites can't
    send one without asking first) and not marked as coming from another site."""
    if request.headers.get("Sec-Fetch-Site", "same-origin") not in ("same-origin", "none"):
        raise web.HTTPForbidden(text="only from PrintWarden's own page")
    if request.content_type != "application/json":
        raise web.HTTPUnsupportedMediaType(text="send JSON")


def info(sup) -> dict:
    cfg = sup.cfg
    out = Path(cfg.output_dir)
    return {"dir": str(out), "exists": out.is_dir(), "writable": os.access(out, os.W_OK),
            "disk": disk(out), "where": where(out), "docker": in_docker(),
            "roots": [str(r) for r in cfg.storage_roots()],
            "low": sup.storage.last.get("low", False)}


async def get_storage(request: web.Request) -> web.Response:
    sup = request.app["sup"]
    return web.json_response(await asyncio.to_thread(info, sup))


async def list_files(request: web.Request) -> web.Response:
    sup = request.app["sup"]
    data = await asyncio.to_thread(info, sup)
    data["folders"] = await asyncio.to_thread(scan, Path(sup.cfg.output_dir))
    return web.json_response(data)


async def get_file(request: web.Request) -> web.StreamResponse:
    sup = request.app["sup"]
    path = file_path(sup.cfg.output_dir, request.match_info["folder"], request.match_info["file"])
    if not path.is_file():
        raise web.HTTPNotFound()
    ext = path.suffix.lower()
    headers = {"X-Content-Type-Options": "nosniff", "Cache-Control": "no-cache",
               "Content-Security-Policy": "sandbox; default-src 'none'"}
    if ext in SHOW_TYPES and "download" not in request.query:
        headers["Content-Type"] = SHOW_TYPES[ext]
    else:
        headers["Content-Type"] = "application/octet-stream"
        safe = re.sub(r'["\\\r\n]', "_", path.name)
        headers["Content-Disposition"] = f'attachment; filename="{safe}"'
    return web.FileResponse(path, headers=headers)


async def delete_files(request: web.Request) -> web.Response:
    _guard(request)
    sup = request.app["sup"]
    try:
        body = await request.json()
        items = [(str(i["folder"]), str(i["name"])) for i in body.get("files") or []]
    except (ValueError, TypeError, KeyError, AttributeError):
        return web.json_response({"error": "send {files: [{folder, name}]}"}, status=400)
    if len(items) > 5000:
        return web.json_response({"error": "too many files at once"}, status=400)
    freed, done, failed = 0, 0, []
    for folder, name in items:
        try:
            freed += await asyncio.to_thread(remove, sup.cfg.output_dir, folder, name,
                                             sup.storage.removed)
            done += 1
        except (OSError, web.HTTPException) as e:
            failed.append(f"{folder}/{name}: {getattr(e, 'text', None) or e}")
    if done:
        log.info("deleted %d file(s), %.1f MB, from the Timelapses page", done, freed / 1e6)
        sup.storage.wake.set()
    return web.json_response({"deleted": done, "freed": freed, "failed": failed})


async def test_folder(request: web.Request) -> web.Response:
    """Settings' Check button: is this folder allowed, there (or can it be made),
    writable, and where does it live."""
    _guard(request)
    from . import config
    sup = request.app["sup"]
    try:
        body = await request.json()
        path = config.check_output_dir(sup.cfg, body.get("dir"))
    except (ValueError, TypeError, AttributeError) as e:
        return web.json_response({"ok": False, "error": str(e)})
    return web.json_response(await asyncio.to_thread(_try_folder, path))


def _try_folder(path: Path) -> dict:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".printwarden-write-test"
        probe.write_bytes(b"ok")
        probe.unlink()
    except OSError as e:
        return {"ok": False, "error": f"can't write to {path}: {e.strerror or e}",
                "dir": str(path)}
    return {"ok": True, "dir": str(path), "disk": disk(path), "where": where(path)}


def routes() -> list:
    return [
        web.get("/api/storage", get_storage),
        web.post("/api/storage/check-folder", test_folder),
        web.get("/api/files", list_files),
        web.get("/api/files/{folder}/{file}", get_file),
        web.post("/api/files/delete", delete_files),
    ]

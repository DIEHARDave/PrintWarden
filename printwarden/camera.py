"""Cameras that aren't attached to a printer, given a snapshot address a printer can use.

A printer without a camera of its own can still take timelapse frames: its
moonraker-timelapse fetches each frame from the snapshot address in its Moonraker
webcam list, with curl and a 2 s limit. The page's "On printer" option puts
http://<PrintWarden>/api/cameras/<printer host>/snapshot.jpg there, and this module
answers it from the camera typed in Settings (Custom...):

- http(s):// MJPEG streams and snapshot addresses: one picture per request (the
  first JPEG of a stream);
- rtsp(s):// streams: one ffmpeg per camera keeps the stream open and holds the
  latest frame, since opening RTSP for each frame takes longer than 2 s. It stops
  after IDLE_STOP seconds without a request.

moonraker-timelapse saves whatever curl gets (curl -s, no -f), an error page too,
so the snapshot route drops the connection rather than answer without a picture.
"""

import asyncio
import json
import logging
import re
import time
from pathlib import Path

import aiohttp
from aiohttp import web

from . import config

log = logging.getLogger("camera")
STORE = config.DATA_DIR / "cameras.json"
KEY_RE = re.compile(r"^[A-Za-z0-9.-]{1,253}$")       # the printer's host
SNAP_TIMEOUT = 1.6        # an http camera's picture; curl on the printer gives up at 2 s
FIRST_FRAME_WAIT = 1.6    # an RTSP camera that is still starting up
FRESH = 10                # seconds a held RTSP frame counts as current
STALE_OK = 30             # seconds the last good picture stands in when the camera fails
IDLE_STOP = 30 * 60       # an RTSP camera nobody asked for in this long is closed
RTSP_FPS = 2
MAX_FRAME = 8 * 1024 * 1024
WEBCAM_NAME = "PrintWarden camera"   # the entry this adds to a printer's Moonraker webcam list
MOONRAKER_TIMEOUT = aiohttp.ClientTimeout(total=6)
SOI, EOI = b"\xff\xd8", b"\xff\xd9"


def normalize(url: str) -> str:
    """A camera address as typed in Settings; a bare IP:port/path means http://."""
    url = (url or "").strip()
    if re.match(r"^(\d{1,3}(\.\d{1,3}){3}|[a-z0-9-]+(\.[a-z0-9-]+)+)(:\d+)?([/?]|$)", url, re.I):
        url = "http://" + url
    if not re.match(r"^(https?|rtsps?)://[^\s]+$", url, re.I) or len(url) > 2000:
        raise ValueError("camera address must be http://, https://, rtsp:// or rtsps://")
    return url


def is_rtsp(url: str) -> bool:
    return url.lower().startswith(("rtsp://", "rtsps://"))


class RtspGrabber:
    """One ffmpeg reading an RTSP camera, keeping its latest frame."""

    def __init__(self, url: str, ffmpeg: str):
        self.url = url
        self.ffmpeg = ffmpeg
        self.frame: bytes | None = None
        self.frame_at = 0.0
        self.asked = time.monotonic()
        self.new_frame = asyncio.Event()
        self.task: asyncio.Task | None = None

    def touch(self) -> None:
        self.asked = time.monotonic()
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self._run())

    async def latest(self) -> bytes | None:
        self.touch()
        if self.frame and time.monotonic() - self.frame_at < FRESH:
            return self.frame
        self.new_frame.clear()
        try:
            await asyncio.wait_for(self.new_frame.wait(), FIRST_FRAME_WAIT)
        except asyncio.TimeoutError:
            pass
        return self.frame if self.frame and time.monotonic() - self.frame_at < STALE_OK else None

    async def stop(self) -> None:
        if self.task and not self.task.done():
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass

    async def _run(self) -> None:
        backoff = 2
        while time.monotonic() - self.asked < IDLE_STOP:
            started = time.monotonic()
            try:
                await self._read_once()
            except asyncio.CancelledError:
                raise
            except Exception as e:     # keep trying while someone wants frames
                log.info("RTSP camera %s: %s", _safe(self.url), e)
            if time.monotonic() - started > 60:
                backoff = 2
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)
        log.info("RTSP camera %s closed (nobody asked for %d min)", _safe(self.url), IDLE_STOP // 60)

    async def _read_once(self) -> None:
        proc = await asyncio.create_subprocess_exec(
            self.ffmpeg, "-hide_banner", "-loglevel", "error", "-rtsp_transport", "tcp",
            "-i", self.url, "-an", "-vf", f"fps={RTSP_FPS}", "-q:v", "4",
            "-f", "image2pipe", "-c:v", "mjpeg", "pipe:1",
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)
        buf = b""
        try:
            while time.monotonic() - self.asked < IDLE_STOP:
                chunk = await asyncio.wait_for(proc.stdout.read(65536), 20)
                if not chunk:
                    break
                buf += chunk
                # ffmpeg's own JPEGs have no thumbnail, so the first EOI ends a frame
                while True:
                    start = buf.find(SOI)
                    end = buf.find(EOI, start + 2) if start >= 0 else -1
                    if end < 0:
                        if start > 0:
                            buf = buf[start:]
                        if len(buf) > MAX_FRAME:
                            buf = b""
                        break
                    self.frame = buf[start:end + 2]
                    self.frame_at = time.monotonic()
                    self.new_frame.set()
                    buf = buf[end + 2:]
            if proc.returncode is None and time.monotonic() - self.asked >= IDLE_STOP:
                return
            err = b""
            if proc.stderr:
                try:
                    err = await asyncio.wait_for(proc.stderr.read(2000), 1)
                except asyncio.TimeoutError:
                    pass
            raise RuntimeError("ffmpeg stopped: " + (err.decode(errors="replace").strip()[-300:] or "no video"))
        except asyncio.TimeoutError:
            raise RuntimeError("no video for 20 s")
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()


def _safe(url: str) -> str:
    """The address without its password, for logs."""
    return re.sub(r"//[^/@]*@", "//***@", url)


async def _first_jpeg(resp: aiohttp.ClientResponse) -> bytes | None:
    """The picture of a snapshot address, or the first frame of an MJPEG stream."""
    ctype = resp.headers.get("Content-Type", "").lower()
    if not ctype.startswith("multipart/"):
        data = await resp.content.read(MAX_FRAME)
        return data if data.startswith(SOI) else None
    buf = b""
    while len(buf) < MAX_FRAME:
        chunk = await resp.content.read(65536)
        if not chunk:
            return None
        buf += chunk
        start = buf.find(SOI)
        if start < 0:
            continue
        # A part's Content-Length, when the stream gives one, beats searching for EOI
        m = re.search(rb"content-length:\s*(\d+)\r?\n\r?\n", buf[:start + 2], re.I)
        if m and m.end() == start:
            n = int(m.group(1))
            if len(buf) - start >= n:
                return buf[start:start + n]
            continue
        end = buf.find(EOI, start + 2)
        if end >= 0:
            return buf[start:end + 2]
    return None


class Cameras:
    """Camera addresses by printer host, kept in /data/cameras.json."""

    def __init__(self, session: aiohttp.ClientSession, ffmpeg: str, path: Path = STORE):
        self.session = session
        self.ffmpeg = ffmpeg
        self.path = path
        try:
            self.urls: dict[str, str] = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            self.urls = {}
        self.grabbers: dict[str, RtspGrabber] = {}
        self.last: dict[str, tuple[bytes, float]] = {}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.urls, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    async def set(self, key: str, url: str) -> None:
        url = normalize(url)
        if self.urls.get(key) != url:
            await self.forget(key, save=False)
            self.urls[key] = url
            self._save()
        if is_rtsp(url):
            self._grabber(key).touch()     # warm up, so the first frame is ready

    async def forget(self, key: str, save: bool = True) -> None:
        g = self.grabbers.pop(key, None)
        if g:
            await g.stop()
        self.last.pop(key, None)
        if save and self.urls.pop(key, None) is not None:
            self._save()

    async def close(self) -> None:
        for g in self.grabbers.values():
            await g.stop()

    def _grabber(self, key: str) -> RtspGrabber:
        g = self.grabbers.get(key)
        if g is None or g.url != self.urls[key]:
            g = self.grabbers[key] = RtspGrabber(self.urls[key], self.ffmpeg)
        return g

    async def snapshot(self, key: str) -> bytes | None:
        url = self.urls.get(key)
        if not url:
            return None
        jpeg = None
        if is_rtsp(url):
            jpeg = await self._grabber(key).latest()
        else:
            try:
                async with self.session.get(url, timeout=aiohttp.ClientTimeout(total=SNAP_TIMEOUT)) as resp:
                    if resp.status == 200:
                        jpeg = await _first_jpeg(resp)
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
                log.debug("camera %s: %s", _safe(url), e)
        now = time.monotonic()
        if jpeg:
            self.last[key] = (jpeg, now)
            return jpeg
        old = self.last.get(key)
        return old[0] if old and now - old[1] < STALE_OK else None


# --- the printer's Moonraker webcam list ---

def _moonraker(request: web.Request, host: str) -> tuple[str, dict]:
    """Moonraker's address and API key header for a printer, from the server's
    printer settings when it has them."""
    p = next((p for p in request.app["sup"].cfg.printers if p.host == host), None)
    port = p.port if p else 7125
    headers = {"X-Api-Key": p.api_key} if p and p.api_key else {}
    return f"http://{host}:{port}", headers


async def register(request: web.Request, host: str, url: str, base: str) -> None:
    """Add (or update) the camera in the printer's Moonraker webcam list, with this
    server's snapshot address, and make moonraker-timelapse take frames from it."""
    mr, headers = _moonraker(request, host)
    own = f"{base}/api/cameras/{host}"
    rtsp = is_rtsp(url)
    cam = {
        "name": WEBCAM_NAME, "enabled": True, "location": "printer",
        # Mainsail and Fluidd show an RTSP camera through this server, snapshot by snapshot
        "service": "mjpegstreamer-adaptive" if rtsp else "mjpegstreamer",
        "target_fps": RTSP_FPS if rtsp else 15,
        "stream_url": f"{own}/stream.mjpg" if rtsp else url,
        "snapshot_url": f"{own}/snapshot.jpg",
    }
    session = request.app["sup"].session
    async with session.post(f"{mr}/server/webcams/item", json=cam, headers=headers,
                            timeout=MOONRAKER_TIMEOUT) as resp:
        if resp.status != 200:
            raise web.HTTPBadGateway(text=f"the printer's Moonraker said {resp.status}: "
                                          + (await resp.text())[:200])
    # No moonraker-timelapse on the printer: nothing to point at the camera
    try:
        async with session.post(f"{mr}/machine/timelapse/settings", params={"camera": WEBCAM_NAME},
                                headers=headers, timeout=MOONRAKER_TIMEOUT):
            pass
    except (aiohttp.ClientError, asyncio.TimeoutError):
        pass
    _refresh_detectors(request, host)


async def unregister(request: web.Request, host: str) -> None:
    mr, headers = _moonraker(request, host)
    try:
        async with request.app["sup"].session.delete(
                f"{mr}/server/webcams/item", params={"name": WEBCAM_NAME}, headers=headers,
                timeout=MOONRAKER_TIMEOUT):
            pass
    except (aiohttp.ClientError, asyncio.TimeoutError):
        pass       # printer offline: the entry stays, and still works while this server runs
    _refresh_detectors(request, host)


def _refresh_detectors(request: web.Request, host: str) -> None:
    """AI Monitoring reads the webcam list again on its next check."""
    for det, _ in request.app["sup"].detectors.values():
        if det.printer.host == host:
            det.cams_at = 0


# --- routes ---

def _key(request: web.Request) -> str:
    key = request.match_info["key"]
    if not KEY_RE.match(key):
        raise web.HTTPBadRequest(text="bad printer host")
    return key


async def list_cameras(request: web.Request) -> web.Response:
    cams: Cameras = request.app["cameras"]
    return web.json_response({k: _safe(v) for k, v in cams.urls.items()})


async def put_camera(request: web.Request) -> web.Response:
    """Body: {"url": camera address, "base": this server as the printer reaches it}.
    Saves the camera and adds it to the printer's Moonraker webcam list."""
    cams: Cameras = request.app["cameras"]
    key = _key(request)
    try:
        body = await request.json()
        await cams.set(key, str(body.get("url", "")))
        base = str(body.get("base") or f"http://{request.host}").rstrip("/")
        if not re.match(r"^https?://[^\s/]+(/[^\s]*)?$", base):
            raise ValueError("bad base address")
    except (ValueError, AttributeError) as e:
        raise web.HTTPBadRequest(text=str(e) or "bad request")
    try:
        await register(request, key, cams.urls[key], base)
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
        raise web.HTTPBadGateway(text=f"can't reach the printer's Moonraker: {e or type(e).__name__}")
    return web.json_response({"ok": True, "webcam": WEBCAM_NAME})


async def delete_camera(request: web.Request) -> web.Response:
    key = _key(request)
    await request.app["cameras"].forget(key)
    await unregister(request, key)
    return web.json_response({"ok": True})


async def snapshot(request: web.Request) -> web.StreamResponse:
    jpeg = await request.app["cameras"].snapshot(_key(request))
    if jpeg:
        return web.Response(body=jpeg, content_type="image/jpeg",
                            headers={"Cache-Control": "no-store"})
    # No picture: drop the connection. An error page would be saved as a
    # timelapse frame (moonraker-timelapse runs curl -s without -f).
    if request.transport is not None:
        request.transport.abort()
    raise asyncio.CancelledError()


async def stream(request: web.Request) -> web.StreamResponse:
    """MJPEG made from the snapshots, for Mainsail or Fluidd to show the camera
    (an RTSP camera's own stream can't play in a browser)."""
    cams: Cameras = request.app["cameras"]
    key = _key(request)
    if key not in cams.urls:
        raise web.HTTPNotFound(text="no camera for this printer")
    resp = web.StreamResponse(headers={
        "Content-Type": "multipart/x-mixed-replace;boundary=pwframe", "Cache-Control": "no-store"})
    await resp.prepare(request)
    sent = None
    try:
        while True:
            jpeg = await cams.snapshot(key)
            if jpeg and jpeg is not sent:
                await resp.write(b"--pwframe\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                 + str(len(jpeg)).encode() + b"\r\n\r\n" + jpeg + b"\r\n")
                sent = jpeg
            await asyncio.sleep(1 / RTSP_FPS)
    except (ConnectionResetError, ConnectionError):
        pass
    return resp


def routes() -> list:
    return [
        web.get("/api/cameras", list_cameras),
        web.put("/api/cameras/{key}", put_camera),
        web.delete("/api/cameras/{key}", delete_camera),
        web.get("/api/cameras/{key}/snapshot.jpg", snapshot),
        web.get("/api/cameras/{key}/stream.mjpg", stream),
    ]

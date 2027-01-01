"""Live video through this server: cameras as H.264 over WebRTC.

A printer's camera usually comes as MJPEG, a full picture every frame, straight
from the printer: 10 to 15 Mbit/s, for every viewer. Away from home that is slow,
and each viewer loads the printer. Here one ffmpeg per camera and quality reads
the camera, and MediaMTX (MIT) hands the video to every browser watching it.
ffmpeg runs only while somebody watches.

- One connection per camera, whatever is watched: a printer on Wi-Fi shares its
  bandwidth between its viewers (a Sovol M1D: 15 frames a second for one, 7 each
  for two). Source reads the camera and hands its pictures to the ffmpegs over
  localhost. RTSP cameras serve several readers themselves.
- MediaMTX listens on localhost, except for the video itself: cfg.video.port,
  UDP and TCP, straight to the browser. The page's offer comes through
  POST /api/video, so nothing else has to be reachable.
- The server can't see its own LAN address from inside a container. The browser
  can: the host it opened this page at goes into MediaMTX's answer.
- A camera that already sends WebRTC (camera-streamer, the Snapmaker U1) is
  refused: it is as light as this, and its MJPEG feed can stop a U1's print.
"""

import asyncio
import hashlib
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import socket
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

from . import camera, config, remote, storage

log = logging.getLogger("video")
FEED = Path(__file__).with_name("videofeed.py")
PLACEHOLDER = "192.0.2.1"       # stands in MediaMTX's answers for this server's address
MAX_SDP = 64 * 1024
START_WAIT = 12                 # seconds a camera gets to send its first picture
IDLE_STOP = 10                  # seconds ffmpeg runs on after the last viewer left
# A tile on the page, and the enlarged view
QUALITIES = {
    "tile": {"width": 640, "fps": 10, "crf": 26, "kbit": 800},
    "full": {"width": 1920, "fps": 30, "crf": 22, "kbit": 5000},
}


class Unavailable(Exception):
    """No video now; the text says why."""


class Busy(Unavailable):
    """This computer already encodes as many cameras as it should."""


def find_binary() -> str | None:
    own = os.environ.get("PRINTWARDEN_MEDIAMTX", "").strip()
    if own:
        return own if os.access(own, os.X_OK) else None
    return shutil.which("mediamtx")


def check_url(url: str) -> str:
    url = camera.normalize(url)
    if re.search(r"/webrtc/?$", url.split("?", 1)[0], re.I):
        raise ValueError("this camera has its own WebRTC player")
    return url


def feed_command(ffmpeg: str, old_ffmpeg: bool, url: str, quality: str, target: str) -> list[str]:
    q = QUALITIES[quality]
    if camera.is_rtsp(url):
        source = ["-rtsp_transport", "tcp", "-fflags", "nobuffer", "-i", url]
    else:
        source = ["-f", "mpjpeg", "-use_wallclock_as_timestamps", "1", "-fflags", "nobuffer",
                  "-rw_timeout", "10000000", "-i", url]
    # Drops frames above the limit, never makes up extra ones for a slow camera:
    # the first frame in each 1/fps slot stays (slots a fifth shorter at full
    # size, so a 30 fps camera's uneven frames don't share one)
    slots = q["fps"] * (1.2 if quality == "full" else 1)
    limit = f"select='isnan(prev_selected_t)+gt(floor(t*{slots:g})\\,floor(prev_selected_t*{slots:g}))'"
    scale = f"scale='trunc(min(iw\\,{q['width']})/2)*2':-2:out_range=tv"
    return [ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", *source,
            "-an", "-vf", f"{limit},{scale},format=yuv420p",
            *(["-vsync", "vfr"] if old_ffmpeg else ["-fps_mode", "vfr"]),
            "-c:v", "libx264", "-preset", "superfast", "-tune", "zerolatency",
            "-profile:v", "baseline", "-threads", "2", "-crf", str(q["crf"]),
            "-maxrate", f"{q['kbit']}k", "-bufsize", f"{q['kbit']}k", "-g", "30",
            "-f", "rtsp", "-rtsp_transport", "tcp", target]


def put_addresses(sdp: str, addresses: list[str]) -> str:
    """MediaMTX's answer, with this server's real addresses in its candidates."""
    out = []
    for line in sdp.splitlines():
        if line.startswith("a=candidate:") and f" {PLACEHOLDER} " in line:
            for i, a in enumerate(addresses):
                # Each candidate needs its own foundation
                new = line.replace(f" {PLACEHOLDER} ", f" {a} ", 1)
                out.append(re.sub(r"^a=candidate:(\S+)", lambda m: f"a=candidate:{m[1]}{i or ''}", new))
        else:
            out.append(line)
    return "\r\n".join(out) + "\r\n"


def _free_ports(n: int) -> list[int]:
    socks = [socket.socket() for _ in range(n)]
    try:
        for s in socks:
            s.bind(("127.0.0.1", 0))
        return [s.getsockname()[1] for s in socks]
    finally:
        for s in socks:
            s.close()


async def mjpeg_frames(content: aiohttp.StreamReader):
    """The JPEG pictures of an MJPEG stream."""
    buf = b""
    while True:
        chunk = await content.read(256 * 1024)
        if not chunk:
            return
        buf += chunk
        while (start := buf.find(camera.SOI)) >= 0:
            # A part's Content-Length, when the camera gives one, beats looking for the end
            m = re.search(rb"content-length:\s*(\d+)[^\xff]*$", buf[:start], re.I)
            if m:
                end = start + int(m[1])
                if len(buf) < end:
                    break
            else:
                end = buf.find(camera.EOI, start + 2) + 2
                if end < 2:
                    break
            yield buf[start:end]
            buf = buf[end:]
        if len(buf) > camera.MAX_FRAME:
            buf = b""


class Source:
    """One MJPEG camera, read once for all its ffmpegs."""

    def __init__(self, session: aiohttp.ClientSession, url: str):
        self.session, self.url = session, url
        self.frame = b""
        self.count = 0
        self.readers = 0
        self.ended = False
        self.news = asyncio.Condition()
        self.task: asyncio.Task | None = None

    async def _run(self) -> None:
        try:
            async with self.session.get(self.url, timeout=aiohttp.ClientTimeout(
                    total=None, sock_connect=5, sock_read=10)) as r:
                if r.status == 200:
                    async for jpeg in mjpeg_frames(r.content):
                        async with self.news:
                            self.frame, self.count = jpeg, self.count + 1
                            self.news.notify_all()
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as e:
            log.info("camera %s: %s", camera._safe(self.url), e or type(e).__name__)
        finally:
            self.ended = True          # the ffmpegs end too; MediaMTX starts them again
            async with self.news:
                self.news.notify_all()

    async def serve(self, request: web.Request) -> web.StreamResponse:
        resp = web.StreamResponse(headers={"Content-Type": "multipart/x-mixed-replace;boundary=pwframe"})
        self.readers += 1
        if self.task is None:
            self.task = asyncio.create_task(self._run())
        try:
            await resp.prepare(request)
            seen = 0
            while True:
                async with self.news:
                    await self.news.wait_for(lambda: self.count != seen or self.ended)
                    jpeg, seen = self.frame, self.count
                if self.ended:
                    return resp
                await resp.write(b"--pwframe\r\nContent-Type: image/jpeg\r\nContent-Length: "
                                 + str(len(jpeg)).encode() + b"\r\n\r\n" + jpeg + b"\r\n")
        except (ConnectionError, aiohttp.ClientError):
            return resp                # its ffmpeg stopped
        finally:
            self.readers -= 1
            if not self.readers:
                self.ended = True
                self.task.cancel()


class Video:
    def __init__(self, sup):
        self.sup = sup
        self.binary = find_binary()
        self.proc: asyncio.subprocess.Process | None = None
        self.lock = asyncio.Lock()
        self.dir: Path | None = None
        self.old_ffmpeg = False
        self.starting: dict[str, int] = {}    # feeds being opened now: id -> requests
        self.quality: dict[str, str] = {}
        self.failed_at = 0.0
        self.sources: dict[str, Source] = {}
        self.urls: dict[str, str] = {}
        self.runner: web.AppRunner | None = None

    @property
    def available(self) -> bool:
        return bool(self.binary and self.sup.cfg.video.enabled)

    def limit(self, quality: str) -> int:
        """How many cameras may be encoded at once in this quality."""
        cpus = os.cpu_count() or 1
        if quality == "full":
            return max(1, cpus // 2)
        return self.sup.cfg.video.max_tiles or max(2, cpus * 2)

    async def close(self) -> None:
        p, self.proc = self.proc, None
        if p and p.returncode is None:
            p.terminate()                     # ends its ffmpegs too
            try:
                await asyncio.wait_for(p.wait(), 5)
            except asyncio.TimeoutError:
                p.kill()
                await p.wait()
        if self.runner:
            for s in self.sources.values():
                if s.task:
                    s.task.cancel()
            await self.runner.cleanup()
            self.runner = None
            self.sources.clear()
        if self.dir:
            shutil.rmtree(self.dir, ignore_errors=True)
            self.dir = None

    async def _serve_source(self, request: web.Request) -> web.StreamResponse:
        url = self.urls.get(request.match_info["cam"])
        if not secrets.compare_digest(request.match_info["key"], self.key) or url is None:
            raise web.HTTPNotFound()
        s = self.sources.get(url)
        if s is None or s.ended:
            s = self.sources[url] = Source(self.sup.session, url)
        return await s.serve(request)

    def _local_source(self, url: str) -> str:
        cam = hashlib.sha256(url.encode()).hexdigest()[:20]
        self.urls[cam] = url
        return f"http://127.0.0.1:{self.feed}/{self.key}/{cam}"

    async def _ffmpeg_version(self) -> None:
        """-fps_mode came with ffmpeg 5.1 (Ubuntu 22.04 has 4.4)."""
        try:
            p = await asyncio.create_subprocess_exec(
                self.sup.cfg.ffmpeg.binary, "-version",
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            out, _ = await asyncio.wait_for(p.communicate(), 10)
        except (OSError, asyncio.TimeoutError) as e:
            raise Unavailable(f"ffmpeg: {e or 'no answer'}") from None
        m = re.match(rb"ffmpeg version n?(\d+)\.(\d+)", out)
        self.old_ffmpeg = bool(m and (int(m[1]), int(m[2])) < (5, 1))

    async def _ensure(self) -> None:
        """MediaMTX runs from the first viewer on."""
        if self.proc and self.proc.returncode is None:
            return
        if time.monotonic() - self.failed_at < 30 and self.failed_at:
            raise Unavailable("the video server didn't start")
        await self.close()
        await self._ffmpeg_version()
        self.dir = Path(tempfile.mkdtemp(prefix="printwarden-video-"))     # 0700: camera passwords
        self.rtsp, self.http, self.api, self.feed = _free_ports(4)
        self.key = secrets.token_hex(16)
        app = web.Application()
        app.add_routes([web.get("/{key}/{cam}", self._serve_source)])
        self.runner = web.AppRunner(app, access_log=None, shutdown_timeout=1)
        await self.runner.setup()
        await web.TCPSite(self.runner, "127.0.0.1", self.feed).start()
        port = self.sup.cfg.video.port
        conf = {
            "logLevel": "warn", "api": True, "apiAddress": f"127.0.0.1:{self.api}",
            "rtmp": False, "hls": False, "srt": False, "moq": False,
            "rtsp": True, "rtspTransports": ["tcp"], "rtspAddress": f"127.0.0.1:{self.rtsp}",
            "webrtc": True, "webrtcAddress": f"127.0.0.1:{self.http}",
            "webrtcLocalUDPAddress": f":{port}", "webrtcLocalTCPAddress": f":{port}",
            "webrtcIPsFromInterfaces": False, "webrtcAdditionalHosts": [PLACEHOLDER],
            "webrtcICEServers2": [],
            # Other programs on this computer reach localhost too
            "authMethod": "internal",
            "authInternalUsers": [{"user": "pw", "pass": self.key, "permissions": [
                {"action": "read"}, {"action": "publish"}, {"action": "api"}]}],
            "paths": {"~^[0-9a-f]{20}$": {
                "runOnDemand": f'"{sys.executable}" "{FEED}" "{self.dir}"',
                "runOnDemandRestart": True,
                "runOnDemandStartTimeout": f"{START_WAIT}s",
                "runOnDemandCloseAfter": f"{IDLE_STOP}s"}},
        }
        file = self.dir / "mediamtx.yml"
        file.write_text(json.dumps(conf), encoding="utf-8")       # JSON is YAML
        try:
            self.proc = await asyncio.create_subprocess_exec(
                self.binary, str(file), stdin=asyncio.subprocess.DEVNULL)
        except OSError as e:
            self.failed_at = time.monotonic()
            raise Unavailable(f"the video server didn't start: {e}") from None
        for _ in range(50):
            if self.proc.returncode is not None:
                break
            try:
                await self._paths()
                self.failed_at = 0.0
                log.info("video server running, video on port %d", port)
                return
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
                await asyncio.sleep(0.1)
        await self.close()
        self.failed_at = time.monotonic()
        raise Unavailable(f"the video server didn't start (is port {port} free?)")

    def _auth(self) -> aiohttp.BasicAuth:
        return aiohttp.BasicAuth("pw", self.key)

    async def _paths(self) -> set[str]:
        async with self.sup.session.get(
                f"http://127.0.0.1:{self.api}/v3/paths/list", auth=self._auth(),
                params={"itemsPerPage": "1000"}, timeout=aiohttp.ClientTimeout(total=3)) as r:
            r.raise_for_status()
            return {i["name"] for i in (await r.json())["items"]}

    async def offer(self, url: str, quality: str, sdp: str, addresses: list[str]) -> str:
        """The answer to a browser's offer."""
        feed = hashlib.sha256(f"{quality} {url}".encode()).hexdigest()[:20]
        async with self.lock:
            await self._ensure()
            try:
                running = await self._paths() | set(self.starting)
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
                raise Unavailable(f"the video server doesn't answer: {e}") from None
            same = sum(1 for f in running if self.quality.get(f) == quality)
            if feed not in running and same >= self.limit(quality):
                raise Busy(f"this server already sends {same} camera(s) in this size")
            target = f"rtsp://pw:{self.key}@127.0.0.1:{self.rtsp}/{feed}"
            source = url if camera.is_rtsp(url) else self._local_source(url)
            cmd = feed_command(self.sup.cfg.ffmpeg.binary, self.old_ffmpeg, source, quality, target)
            (self.dir / f"{feed}.json").write_text(json.dumps(cmd), encoding="utf-8")
            self.quality[feed] = quality
            self.starting[feed] = self.starting.get(feed, 0) + 1
        try:
            async with self.sup.session.post(
                    f"http://127.0.0.1:{self.http}/{feed}/whep", data=sdp.encode(), auth=self._auth(),
                    headers={"Content-Type": "application/sdp"},
                    timeout=aiohttp.ClientTimeout(total=START_WAIT + 5)) as r:
                text = await r.text()
                if r.status == 400:
                    raise ValueError("the video server didn't take the browser's offer")
                if r.status != 201:
                    raise Unavailable("the camera sent no video")
                return put_addresses(text, addresses)
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            raise Unavailable(f"the video server doesn't answer: {e or type(e).__name__}") from None
        finally:
            self.starting[feed] -= 1
            if not self.starting[feed]:
                del self.starting[feed]


# --- where the browser is ---

def _gateway() -> str:
    """The container's default gateway, from /proc/net/route."""
    try:
        for line in Path("/proc/net/route").read_text().splitlines()[1:]:
            f = line.split()
            if f[1] == "00000000":
                return socket.inet_ntoa(bytes.fromhex(f[2])[::-1])
    except (OSError, ValueError, IndexError):
        pass
    return ""


def is_away(request: web.Request) -> bool:
    """Does this browser come in over PrintWarden's Tailscale? Its packets arrive
    with the Tailscale side's own address: this computer's (native install) or the
    container network's gateway (Docker). A device at home keeps its own."""
    peer = (request.transport.get_extra_info("peername") or ("",))[0] if request.transport else ""
    if remote.is_tailscale_host(peer):
        return True
    if remote.is_tailscale_host(_host_name(request.host)):
        return True
    if remote.remote_dir() is None or not peer:
        return False
    if storage.in_docker():
        return peer == _gateway()
    own = (request.transport.get_extra_info("sockname") or ("",))[0]
    return peer == own and not ipaddress.ip_address(peer).is_loopback


def _host_name(host: str) -> str:
    return urlsplit("//" + (host or "")).hostname or ""


async def own_addresses(request: web.Request) -> list[str]:
    """This server's addresses as the browser may reach them: the one the page was
    opened at first, then the one from Settings."""
    out = []
    saved = urlsplit(config.server_url(request.app["sup"].cfg)).hostname or ""
    for name in (_host_name(request.host), saved):
        if not name:
            continue
        try:
            found = [str(ipaddress.ip_address(name))]
        except ValueError:
            try:
                infos = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(
                    name, None, type=socket.SOCK_DGRAM), 2)
                found = [i[4][0] for i in infos]
            except (OSError, asyncio.TimeoutError):
                continue
        out += [a for a in found if "%" not in a and a not in out]
    return out[:4]


# --- routes ---

def state(request: web.Request) -> dict:
    """For /api/status: can this server send the cameras, and is the browser away?"""
    return {"available": request.app["video"].available, "away": is_away(request)}


async def post_video(request: web.Request) -> web.Response:
    """Body: {"url": camera, "quality": "tile" or "full", "sdp": the browser's offer}."""
    storage._guard(request)
    video: Video = request.app["video"]
    if not video.available:
        return web.json_response({"error": "no video server here"}, status=501)
    try:
        body = await request.json()
        url, quality, sdp = check_url(str(body["url"])), str(body.get("quality", "tile")), str(body["sdp"])
        if quality not in QUALITIES:
            raise ValueError("quality must be tile or full")
        if not sdp.startswith("v=0") or len(sdp) > MAX_SDP:
            raise ValueError("bad offer")
        addresses = await own_addresses(request)
        if not addresses:
            raise Unavailable("can't tell this server's address")
        answer = await video.offer(url, quality, sdp, addresses)
    except Busy as e:
        return web.json_response({"error": str(e), "busy": True}, status=503)
    except Unavailable as e:
        return web.json_response({"error": str(e)}, status=502)
    except (KeyError, TypeError, ValueError) as e:
        return web.json_response({"error": str(e) or "bad request"}, status=400)
    return web.json_response({"sdp": answer})


def routes() -> list:
    return [web.post("/api/video", post_video)]

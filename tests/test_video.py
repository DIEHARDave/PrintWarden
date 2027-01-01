"""Live video through the server: addresses, limits, commands, and the real
MediaMTX + ffmpeg when both are installed."""

import asyncio
import json
import shutil
import sys
import types

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from printwarden import config, video

OFFER_LINE = "a=candidate:1 1 udp 2130706431 192.0.2.1 8189 typ host"


def make_sup(tmp_path, session=None):
    cfg = config.Config(printers=[], output_dir=tmp_path, state_file=tmp_path / "s.json",
                        settings_file=tmp_path / "settings.json")
    return types.SimpleNamespace(cfg=cfg, session=session)


def test_put_addresses():
    out = video.put_addresses(f"v=0\r\n{OFFER_LINE}\r\na=end-of-candidates\r\n", ["10.0.0.5", "fd00::1"])
    assert out.splitlines() == ["v=0", "a=candidate:1 1 udp 2130706431 10.0.0.5 8189 typ host",
                                "a=candidate:11 1 udp 2130706431 fd00::1 8189 typ host",
                                "a=end-of-candidates"]


@pytest.mark.parametrize("url", ["http://u1/webcam/webrtc", "http://u1/webcam/webrtc/?a=1", "file:///etc/passwd",
                                 "concat:a|b", "", "http://a b"])
def test_refused_addresses(url):
    with pytest.raises(ValueError):
        video.check_url(url)


def test_addresses_taken():
    assert video.check_url("192.168.1.5:8080/?action=stream") == "http://192.168.1.5:8080/?action=stream"
    assert video.check_url("rtsp://u:p@cam/1") == "rtsp://u:p@cam/1"


def test_command():
    new = video.feed_command("ffmpeg", False, "http://p/webcam/", "tile", "rtsp://x")
    old = video.feed_command("ffmpeg", True, "rtsp://p/1", "full", "rtsp://x")
    assert "-fps_mode" in new and "-vsync" not in new and "mpjpeg" in new
    assert "-vsync" in old and "-fps_mode" not in old and "mpjpeg" not in old
    assert new[-1] == old[-1] == "rtsp://x"


@pytest.mark.parametrize("length", [True, False])
def test_mjpeg_frames(length):
    """Whole pictures, however the bytes arrive; a thumbnail's end doesn't cut one that gives its length."""
    pics = [b"\xff\xd8\xff" + bytes([i]) * 50 + (b"\xff\xd9thumb" if length else b"") + b"\xff\xd9" for i in range(3)]
    data = b"".join(b"--b\r\nContent-Type: image/jpeg\r\n"
                    + (b"Content-Length: %d\r\nX-Time: 1\r\n" % len(p) if length else b"") + b"\r\n" + p + b"\r\n" for p in pics)

    class Content:
        def __init__(self, step): self.parts = [data[i:i + step] for i in range(0, len(data), step)]
        async def read(self, n): return self.parts.pop(0) if self.parts else b""

    async def go(step):
        return [f async for f in video.mjpeg_frames(Content(step))]
    for step in (1, 7, 64, 10000):
        assert asyncio.run(go(step)) == pics


def request(peer, host="192.168.1.20:8095", own="172.18.0.2"):
    info = {"peername": (peer, 1), "sockname": (own, 8095)}
    return types.SimpleNamespace(host=host, transport=types.SimpleNamespace(get_extra_info=info.get))


@pytest.mark.parametrize("docker,installed,peer,host,own,away", [
    (True, True, "172.18.0.1", "192.168.1.20:8095", "172.18.0.2", True),     # Tailscale container
    (True, True, "192.168.1.80", "192.168.1.20:8095", "172.18.0.2", False),  # at home
    (True, False, "172.18.0.1", "192.168.1.20:8095", "172.18.0.2", False),   # Docker Desktop, no Tailscale
    (False, True, "192.168.1.20", "192.168.1.20:8095", "192.168.1.20", True),
    (False, True, "127.0.0.1", "localhost:8095", "127.0.0.1", False),
    (False, False, "100.101.1.2", "192.168.1.20:8095", "192.168.1.20", True),
    (False, False, "192.168.1.9", "pw.tail1.ts.net:8095", "192.168.1.20", True)])
def test_away(monkeypatch, docker, installed, peer, host, own, away):
    monkeypatch.setattr(video.storage, "in_docker", lambda: docker)
    monkeypatch.setattr(video.remote, "remote_dir", lambda: "/remote" if installed else None)
    monkeypatch.setattr(video, "_gateway", lambda: "172.18.0.1")
    assert video.is_away(request(peer, host, own)) is away


def serve(sup, fn):
    async def go():
        async with aiohttp.ClientSession() as session:
            sup.session = session
            app = web.Application()
            app["sup"] = sup
            app["video"] = video.Video(sup)
            app.add_routes(video.routes())
            try:
                async with TestClient(TestServer(app)) as c:
                    return await fn(c, app["video"])
            finally:
                await app["video"].close()
    return asyncio.run(go())


def test_requests_checked(tmp_path):
    async def go(c, v):
        v.binary = None
        ok = {"url": "http://cam/", "quality": "tile", "sdp": "v=0\r\n"}
        assert (await c.post("/api/video", json=ok)).status == 501
        v.binary = "/nonexistent"
        assert (await c.post("/api/video", data="x")).status == 415
        assert (await c.post("/api/video", json=ok, headers={"Sec-Fetch-Site": "cross-site"})).status == 403
        for bad in ({**ok, "url": "file:///x"}, {**ok, "quality": "huge"}, {**ok, "sdp": "hello"}, {}, []):
            assert (await c.post("/api/video", json=bad)).status == 400, bad
    serve(make_sup(tmp_path), go)


def test_limit_and_sharing(tmp_path):
    """Another viewer of a running camera is free; a new camera over the limit isn't taken."""
    async def go(c, v):
        v.sup.cfg.video.max_tiles = 1
        v.dir, v.key, v.http, v.rtsp, v.api, v.feed = tmp_path, "k", 1, 1, 1, 1
        running = set()

        async def nothing(): pass
        async def paths(): return set(running)
        v._ensure, v._paths = nothing, paths
        with pytest.raises(video.Unavailable) as e:      # taken, but nothing answers on port 1
            await v.offer("http://a/", "tile", "v=0", ["10.0.0.1"])
        assert not isinstance(e.value, video.Busy) and not v.starting
        running |= set(v.quality)
        with pytest.raises(video.Busy):
            await v.offer("http://b/", "tile", "v=0", ["10.0.0.1"])
        for url, q in (("http://a/", "tile"), ("http://b/", "full")):
            with pytest.raises(video.Unavailable) as e:
                await v.offer(url, q, "v=0", ["10.0.0.1"])
            assert not isinstance(e.value, video.Busy)
        v.dir = None
    serve(make_sup(tmp_path), go)


@pytest.mark.skipif(sys.platform != "linux" or not video.find_binary() or not shutil.which("ffmpeg"),
                    reason="needs MediaMTX and ffmpeg")
def test_real_video_server(tmp_path):
    """A camera goes in as MJPEG and comes out of MediaMTX as H.264 of tile size; a
    dead camera and a second start are handled."""
    async def go(c, v):
        gen = await asyncio.create_subprocess_exec(
            "ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc=size=1280x720:rate=15", "-t", "2",
            "-f", "mpjpeg", "pipe:1", stdout=asyncio.subprocess.PIPE)
        jpegs, _ = await gen.communicate()

        open_now, most = 0, 0

        async def stream(request):
            nonlocal open_now, most
            open_now += 1
            most = max(most, open_now)
            r = web.StreamResponse(headers={"Content-Type": "multipart/x-mixed-replace;boundary=ffmpeg"})
            await r.prepare(request)
            try:
                while True:
                    for i in range(0, len(jpegs), len(jpegs) // 20):
                        await r.write(jpegs[i:i + len(jpegs) // 20])
                        await asyncio.sleep(0.1)
            except (ConnectionError, asyncio.CancelledError):
                return r
            finally:
                open_now -= 1
        cam = web.Application()
        cam.add_routes([web.get("/", stream)])
        async with TestServer(cam, skip_url_asserts=True) as s:
            v.sup.cfg.video.port = video._free_ports(1)[0]
            await v._ensure()
            first = v.proc.pid
            await v._ensure()
            assert v.proc.pid == first
            url = str(s.make_url("/"))
            # Not a full WebRTC offer: MediaMTX refuses it, but the feed's file is written
            for quality in ("tile", "full"):
                with pytest.raises((ValueError, video.Unavailable)):
                    await v.offer(url, quality, "v=0\r\n", ["127.0.0.1"])

            async def size(feed):
                probe = await asyncio.create_subprocess_exec(
                    "ffprobe", "-v", "error", "-rtsp_transport", "tcp", "-show_entries",
                    "stream=codec_name,width,height", "-of", "json",
                    f"rtsp://pw:{v.key}@127.0.0.1:{v.rtsp}/{feed}", stdout=asyncio.subprocess.PIPE)
                out, _ = await asyncio.wait_for(probe.communicate(), 30)
                s0 = json.loads(out)["streams"][0]
                return s0["codec_name"], s0["width"], s0["height"]
            sizes = await asyncio.gather(*(size(f) for f in v.quality))
            assert sizes == [("h264", 640, 360), ("h264", 1280, 720)]
            assert most == 1                # both sizes, one connection to the camera
            # The camera's pictures on localhost need the key too
            cam_id = next(iter(v.urls))
            async with v.sup.session.get(f"http://127.0.0.1:{v.feed}/wrong/{cam_id}") as r:
                assert r.status == 404
            # Nobody gets in without the key
            async with v.sup.session.get(f"http://127.0.0.1:{v.api}/v3/paths/list") as r:
                assert r.status == 401
            folder = v.dir
            await v.close()
            assert not folder.exists()
            await asyncio.sleep(0.5)
            assert open_now == 0
    serve(make_sup(tmp_path), go)

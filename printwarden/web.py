"""Monitor + settings web page (aiohttp)."""

import asyncio
import ipaddress
import json
import logging
import re
import time
from importlib import resources

import aiohttp
from aiohttp import web

from . import camera, config, faults, notify, plugin, remote, storage, training, video
from .detect import VISUALIZATION_THRESH
from .detect import Snapshot
from .moonraker import MoonrakerError

log = logging.getLogger("web")
SCAN_TIMEOUT = aiohttp.ClientTimeout(total=4)
SCAN_MAX_HOSTS = 1024
FILE_RE = re.compile(r"^[0-9_]+_[a-z]+\.jpg$")


def _detector(request: web.Request):
    det = request.app["sup"].detector(request.match_info["name"])
    if det is None:
        raise web.HTTPNotFound(text="no such printer")
    return det


def _page(name: str) -> web.Response:
    html = resources.files(__package__).joinpath(f"web/{name}").read_text(encoding="utf-8")
    return web.Response(text=html, content_type="text/html",
                        headers={"Cache-Control": "no-cache"})


async def monitor(request: web.Request) -> web.Response:
    """The PrintWarden page: live cameras, screens, cards and spools, with the
    detectors' boxes drawn over the video. Served at /monitor/ (Pegboard shows it
    in a frame); its links and API calls are relative to the server root, so a
    <base href="/"> goes in first."""
    learn_url(request)
    html = resources.files(__package__).joinpath("web/monitor.html").read_text(encoding="utf-8")
    if request.path != "/":
        html = html.replace("<head>", '<head>\n<base href="/">', 1)
    return web.Response(text=html, content_type="text/html", headers={"Cache-Control": "no-cache"})


# The front page is the page Pegboard Online uses on the site
# (projects.die-hard.net/tools/pegboard/). It asks /api/status, and when this
# server answers it becomes PrintWarden: its own tabs first (the full monitor at
# /monitor/, Timelapses, AI Monitoring, LaneTag), then a Pegboard tab with the
# printer tools and extras. The tool pages are copies under
# web/tools/<name>/index.html, refreshed by tools/sync-pegboard.sh; they keep
# their site paths so their links to each other work.
TOOL_PAGES = ("pegboard", "printer-plugins", "helix-layout", "spool-rack")


async def front(request: web.Request) -> web.Response:
    """The front page, at / (it opens the tab in the hash, e.g. #spools)."""
    learn_url(request)
    page = _page("tools/pegboard/index.html")
    # the page names itself PrintWarden once it finds this server; the tab
    # title says so from the start
    page.text = re.sub(r"<title>[^<]*</title>", "<title>PrintWarden</title>", page.text, count=1)
    # and it knows it is on PrintWarden without waiting for /api/status, which
    # can be slow over Tailscale through a relay
    page.text = page.text.replace("<head>", '<head>\n<meta name="printwarden" content="server">', 1)
    return page


async def tool_page(request: web.Request) -> web.Response:
    name = request.match_info["tool"]
    if name == "printwarden-lite":      # Pegboard on this server shows the full one
        raise web.HTTPFound("/monitor/" + (f"?{request.query_string}" if request.query_string else ""))
    if name not in TOOL_PAGES:
        raise web.HTTPNotFound(text="no such tool")
    if name == "pegboard":              # the front page moved to / (the browser keeps the hash)
        raise web.HTTPFound("/" + (f"?{request.query_string}" if request.query_string else ""))
    if not request.path.endswith("/"):
        raise web.HTTPFound(f"/tools/{name}/")
    return _page(f"tools/{name}/index.html")


async def to_monitor(request: web.Request) -> web.Response:
    raise web.HTTPFound("/monitor/")


def learn_url(request: web.Request) -> None:
    """No address for the printer plugin yet: take the one this page was opened at.
    The server runs in a container and can't see its own LAN address, but a
    browser on the LAN reached it, so printers can too. Not from localhost, nor from
    a Tailscale address (printers can't use one)."""
    sup = request.app["sup"]
    if config.server_url(sup.cfg):
        return
    host = request.host or ""
    name = host.rsplit(":", 1)[0].strip("[]") if not host.endswith("]") else host.strip("[]")
    if not name or name == "localhost" or remote.is_tailscale_host(name):
        return
    try:
        if ipaddress.ip_address(name).is_loopback:
            return
    except ValueError:
        pass
    url = f"{request.scheme}://{host}"
    if not config.URL_RE.match(url):
        return
    sup.cfg.web.url = url
    try:
        config.save_settings(sup.cfg, config.settings_dict(sup.cfg))
        log.info("address for the printer plugin: %s (from a page visit)", url)
    except (OSError, ValueError) as e:
        log.warning("could not save the address %s: %s", url, e)


async def to_main(request: web.Request) -> web.Response:
    """The old Print Watch page is gone; its features are on the main page."""
    raise web.HTTPFound("/")


async def to_label(request: web.Request) -> web.Response:
    raise web.HTTPFound("/label/" + (f"?{request.query_string}" if request.query_string else ""))


async def to_files(request: web.Request) -> web.Response:
    raise web.HTTPFound("/files/")


async def files_page(request: web.Request) -> web.Response:
    """The timelapse folder: watch, download and delete videos, see the space left."""
    return _page("files.html")


async def label_page(request: web.Request) -> web.Response:
    """Mark a camera frame: draw boxes round problems and pick their type."""
    return _page("label.html")


async def status(request: web.Request) -> web.Response:
    sup = request.app["sup"]
    # The live stream URL comes from the webcam list, which is only fetched with a
    # snapshot otherwise; load it for online printers that have not had one yet.
    dets = [d for d in (sup.detector(p.name) for p in sup.cfg.printers)
            if d is not None and d.online and not d.cams]
    if dets:
        await asyncio.gather(*(asyncio.wait_for(d.webcams(), 3) for d in dets),
                             return_exceptions=True)
    printers = []
    for p in sup.cfg.printers:
        det = sup.detector(p.name)
        if det is None:
            continue
        s = det.status()
        # Frames already reviewed on the AI Training page are done with. The card only
        # lists the running print's frames; once it ends they are on the AI Training page.
        done = training.reviewed_flagged(sup)
        active = det.state in ("printing", "paused")
        frames = [f.name for f in det.flagged(this_print=True)] if active else []
        s["flagged"] = [f for f in frames if (p.name, f) not in done]
        s["flagged_reviewed"] = len(frames) - len(s["flagged"])
        printers.append(s)
    return web.json_response({"printers": printers, "interval": sup.cfg.detection.interval,
                              "to_review": training.to_review(sup),
                              "model_ready": sup.model._session is not None,
                              "model_error": sup.model.error,
                              "lanetag": request.app.get("lanetag", False),
                              "video": video.state(request),
                              "storage_low": sup.storage.last.get("low", False)}, dumps=_dumps)


def _numpy_plain(o):
    # A numpy number slipping into the status must not turn it into a 500: the
    # page then hides the AI Monitor row (2026-11-22, float32 fault boxes)
    if hasattr(o, "item"):
        return o.item()
    if hasattr(o, "tolist"):
        return o.tolist()
    raise TypeError(f"Object of type {type(o).__name__} is not JSON serializable")


def _dumps(obj) -> str:
    return json.dumps(obj, default=_numpy_plain)


async def snapshot(request: web.Request) -> web.Response:
    """The last detection frame, or a fresh one from the camera with ?live=1."""
    det = _detector(request)
    snap: Snapshot | None = det.snap
    if request.query.get("live") or snap is None:
        try:
            snap = await det.fetch_snapshot()
        except (MoonrakerError, aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
            raise web.HTTPBadGateway(text=f"snapshot failed: {e or type(e).__name__}")
    return web.Response(body=snap.jpeg, content_type="image/jpeg",
                        headers={"Cache-Control": "no-store",
                                 "X-Snapshot-Time": f"{snap.taken:.0f}"})


async def ignore(request: web.Request) -> web.Response:
    det = _detector(request)
    det.ignore()
    await det.clear_screen()
    return web.json_response({"ok": True})


async def unignore(request: web.Request) -> web.Response:
    _detector(request).unignore()
    return web.json_response({"ok": True})


async def webcams(request: web.Request) -> web.Response:
    """Webcam names with snapshots on any host (the printer may not be saved yet)."""
    sup = request.app["sup"]
    host = request.query.get("host", "").strip()
    try:
        port = int(request.query.get("port") or 7125)
    except ValueError:
        port = 0
    if not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", host) or not 0 < port < 65536:
        raise web.HTTPBadRequest(text="bad host or port")
    try:
        async with sup.session.get(f"http://{host}:{port}/server/webcams/list",
                                   timeout=SCAN_TIMEOUT) as resp:
            resp.raise_for_status()
            cams = (await resp.json(content_type=None))["result"]["webcams"]
    except (aiohttp.ClientError, asyncio.TimeoutError, KeyError, ValueError, OSError) as e:
        raise web.HTTPBadGateway(text=str(e) or type(e).__name__)
    return web.json_response([c.get("name") for c in cams
                              if c.get("snapshot_url") and c.get("service") != "iframe"])


CAMERA_IDLE = 20          # seconds without a frame before an RTSP relay gives up
CAMERA_FPS = 5


async def camera_stream(request: web.Request) -> web.StreamResponse:
    """An RTSP camera (one not attached to a printer) as MJPEG, which the page's
    <img> can show: browsers can't play RTSP. ffmpeg runs while someone watches."""
    url = request.query.get("url", "").strip()
    if (not re.match(r"rtsps?://[^\s]+$", url, re.I)) or len(url) > 2000:
        raise web.HTTPBadRequest(text="url must be rtsp:// or rtsps://")
    binary = request.app["sup"].cfg.ffmpeg.binary
    try:
        proc = await asyncio.create_subprocess_exec(
            binary, "-hide_banner", "-loglevel", "error", "-rtsp_transport", "tcp", "-i", url,
            "-an", "-vf", f"fps={CAMERA_FPS}", "-q:v", "5",
            "-f", "mpjpeg", "-boundary_tag", "pwframe", "pipe:1",
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL)
    except OSError as e:
        raise web.HTTPServiceUnavailable(text=f"ffmpeg: {e}")
    resp = None
    try:
        # Wait for the first bytes before answering, so a dead camera is an
        # error (the page retries) rather than an empty stream
        first = await asyncio.wait_for(proc.stdout.read(65536), CAMERA_IDLE)
        if not first:
            raise web.HTTPBadGateway(text="the camera sent no video")
        resp = web.StreamResponse(headers={
            "Content-Type": "multipart/x-mixed-replace;boundary=pwframe",
            "Cache-Control": "no-cache"})
        await resp.prepare(request)
        await resp.write(first)
        while True:
            chunk = await asyncio.wait_for(proc.stdout.read(65536), CAMERA_IDLE)
            if not chunk:
                break
            await resp.write(chunk)
    except asyncio.TimeoutError:
        if resp is None:
            raise web.HTTPGatewayTimeout(text="the camera sent no video")
    except (ConnectionResetError, ConnectionError):
        pass    # the viewer left
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
    return resp


async def flagged_info(request: web.Request) -> web.Response:
    """What was detected on a flagged frame: boxes to draw, and why it alerted. Frames
    saved before this was recorded get the two models run on them once (moved-part
    areas cannot be worked out again: they need the frames before)."""
    det = _detector(request)
    sup = request.app["sup"]
    name = request.match_info["file"]
    if not FILE_RE.match(name):
        raise web.HTTPNotFound()
    jpg = det.cfg.detection.flagged_dir / det.printer.name / name
    if not jpg.is_file():
        raise web.HTTPNotFound()
    js = jpg.with_suffix(".json")
    if js.is_file():
        try:
            return web.json_response(json.loads(js.read_text(encoding="utf-8")))
        except ValueError:
            pass
    jpeg = jpg.read_bytes()
    kind = name.rsplit("_", 1)[-1][:-4]
    info = {"kind": kind, "reason": "", "boxes": [], "cells": [], "faults": [], "recomputed": True}
    try:
        boxes, size, _ = await sup.model.detect(jpeg)
        info["size"] = list(size)
        info["boxes"] = [b for b in boxes if b["conf"] >= VISUALIZATION_THRESH]
        if sup.fault_model.available:
            fboxes, _ = await sup.fault_model.detect(jpeg)
            info["faults"] = [b for b in fboxes if b["conf"] >= faults.SHOW_CONF]
    except Exception as e:   # models unavailable: say so, cache nothing
        return web.json_response({**info, "error": str(e)})
    try:
        js.write_text(json.dumps(info), encoding="utf-8")
    except OSError:
        pass
    return web.json_response(info)


async def flagged(request: web.Request) -> web.Response:
    det = _detector(request)
    name = request.match_info["file"]
    if not FILE_RE.match(name):
        raise web.HTTPNotFound()
    path = det.cfg.detection.flagged_dir / det.printer.name / name
    if not path.is_file():
        raise web.HTTPNotFound()
    return web.FileResponse(path)


def public_settings(cfg) -> dict:
    """Settings for the page. The Discord webhook URL, the Telegram bot token and the
    mail password never go back to a browser, only whether one is set: anyone who can
    see the screen could use them. A save that leaves one out keeps the saved one; an
    empty string removes it."""
    data = config.settings_dict(cfg)
    for k in config.SECRETS:
        data["notify"][k + "_set"] = bool(data["notify"].pop(k, ""))
    return data


async def get_settings(request: web.Request) -> web.Response:
    return web.json_response(public_settings(request.app["sup"].cfg))


async def put_settings(request: web.Request) -> web.Response:
    sup = request.app["sup"]
    try:
        data = await request.json()
        # Printers renamed on the page: [{"from", "to", "folders"}]. Render history and
        # baseline always follow the name; folders only when the page said so.
        raw = data.pop("renames", None) or []
        names = {p.get("name") for p in data.get("printers") or []}
        renames = [(str(r["from"]), str(r["to"]), bool(r.get("folders"))) for r in raw]
        renames = [r for r in renames if r[0] != r[1] and config.NAME_RE.match(r[0]) and r[1] in names]
        # A new timelapse folder must be there (or be made) and take files first
        new_dir = (data.get("timelapse") or {}).get("output_dir")
        if new_dir is not None and str(new_dir).strip() != str(sup.cfg.output_dir):
            checked = await asyncio.to_thread(storage._try_folder,
                                              config.check_output_dir(sup.cfg, new_dir))
            if not checked["ok"]:
                raise ValueError(checked["error"])
        config.save_settings(sup.cfg, data)
    except (ValueError, TypeError, KeyError) as e:
        return web.json_response({"error": str(e)}, status=400)
    if renames:
        sup.rename_keys([(a, b) for a, b, _ in renames])
    sup.apply()
    sup.storage.wake.set()
    await asyncio.to_thread(remote.sync, sup.cfg)    # new printers: reachable from away too
    if any(f for *_, f in renames):
        await asyncio.to_thread(sup.rename_folders, [(a, b) for a, b, f in renames if f])
    log.info("settings saved from the web page")
    return web.json_response(public_settings(sup.cfg))


CHIP_FIELDS = {"detect": "spaghetti detection", "motion": "detached parts",
               "bed": "bed check", "printer_ai": "printer's own AI detection",
               "timelapse": "timelapse"}


async def set_detect(request: web.Request) -> web.Response:
    """Change one setting of one printer from the chips on the AI Monitor card:
    spaghetti ({"detect": ...}), detached parts ({"motion": ...}), the bed check
    ({"bed": ...}) or the printer's own AI ({"printer_ai": ...}), each off, alert or
    pause; or the timelapse ({"timelapse": "on" or "off"}; on brings back the mode it
    had). A Snapmaker U1's own AI is a switch on the printer: off or pause."""
    sup = request.app["sup"]
    name = request.match_info["name"]
    try:
        body = await request.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    field = next((f for f in CHIP_FIELDS if f in body), "detect")
    detect = str(body.get(field, ""))
    if field == "timelapse":
        if detect not in ("on", "off"):
            return web.json_response({"error": "timelapse must be on or off"}, status=400)
    elif detect not in config.DETECT_MODES:
        return web.json_response({"error": f"{field} must be off, alert or pause"}, status=400)
    if field == "printer_ai":
        det = sup.detector(name)
        if det is not None and det.printer_ai_kind() == "snapmaker":
            if detect == "alert":
                return web.json_response({"error": "this printer's own AI always pauses: "
                                                   "off or pause"}, status=400)
            try:
                await det.set_noodle(detect == "pause")
            except (MoonrakerError, aiohttp.ClientError, asyncio.TimeoutError) as e:
                return web.json_response({"error": f"the printer did not take it: {e}"},
                                         status=502)
            log.info("%s: noodle detection on the printer set to %s from the web page", name,
                     detect)
            return web.json_response({"ok": True, field: detect})
    data = config.settings_dict(sup.cfg)
    for p in data["printers"]:
        if p["name"] == name:
            if field == "timelapse":
                p["mode"] = (p.get("timelapse_on") or "frames") if detect == "on" else "off"
            else:
                p[field] = detect
            break
    else:
        raise web.HTTPNotFound(text="no such printer")
    try:
        config.save_settings(sup.cfg, data)
    except (ValueError, TypeError) as e:
        return web.json_response({"error": str(e)}, status=400)
    sup.apply()
    log.info("%s: %s set to %s from the web page", name, CHIP_FIELDS[field], detect)
    return web.json_response({"ok": True, field: detect})


async def probe(session: aiohttp.ClientSession, host: str, port: int) -> dict | None:
    try:
        async with session.get(f"http://{host}:{port}/printer/info",
                               timeout=SCAN_TIMEOUT) as resp:
            if resp.status not in (200, 503):
                return None
            body = await resp.json(content_type=None)
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError, OSError):
        return None
    if not isinstance(body, dict) or not ("result" in body or "error" in body):
        return None
    info = body.get("result") or {}
    return {"host": host, "port": port, "hostname": info.get("hostname", ""),
            "state": info.get("state", "unknown")}


async def scan(request: web.Request) -> web.Response:
    """Look for Moonraker on port 7125 across a subnet."""
    sup = request.app["sup"]
    data = await request.json()
    try:
        net = ipaddress.ip_network(str(data.get("subnet", "")).strip(), strict=False)
    except ValueError:
        return web.json_response({"error": "subnet must look like 192.168.1.0/24"}, status=400)
    if net.version != 4 or net.num_addresses > SCAN_MAX_HOSTS:
        return web.json_response({"error": "use an IPv4 subnet of /22 or smaller"}, status=400)
    port = int(data.get("port") or 7125)
    sem = asyncio.Semaphore(128)

    async def one(ip):
        async with sem:
            return await probe(sup.session, str(ip), port)

    started = time.monotonic()
    found = [r for r in await asyncio.gather(*(one(ip) for ip in net.hosts())) if r]
    known = {p.host for p in sup.cfg.printers}
    for r in found:
        r["known"] = r["host"] in known
    log.info("scan of %s found %d Moonraker host(s) in %.1fs", net, len(found),
             time.monotonic() - started)
    return web.json_response({"found": found})


async def test_notify(request: web.Request) -> web.Response:
    """Sends a test alert everywhere alerts are set up; says how each one went."""
    sup = request.app["sup"]
    if not sup.notifier.channels():
        return web.json_response({"error": "set up Discord, Telegram or email and save first"},
                                 status=400)
    det = next((d for d, _ in sup.detectors.values()), None)
    snap = det.snap if det else None
    results = await sup.notifier.send(det.mr if det else None, "Test from PrintWarden",
                                      "Failure-detection alerts will look like this.",
                                      0x3D8BE8, snap)
    return web.json_response({"ok": not any(results.values()), "results": results})


async def telegram_chats(request: web.Request) -> web.Response:
    """Chats that wrote to the bot lately, for picking the alert chat on the page.
    Uses the token typed on the page, else the saved one."""
    storage._guard(request)
    sup = request.app["sup"]
    try:
        data = await request.json()
    except ValueError:
        data = {}
    token = str((data or {}).get("token") or "").strip() or sup.cfg.notify.telegram_token
    if not token:
        return web.json_response({"error": "paste the bot token first"}, status=400)
    if not notify.TOKEN_RE.match(token):
        return web.json_response({"error": "that doesn't look like a bot token "
                                           "(123456789:AA... from @BotFather)"}, status=400)
    try:
        chats = await notify.telegram_chats(sup.session, token)
    except ValueError as e:
        return web.json_response({"error": str(e)}, status=502)
    return web.json_response({"chats": chats})


# LaneTag Link (lanetag-link): NFC tag readers and a spool scale on this
# server's USB, at /lanetag/, when the package is installed. Pegboard shows it
# as its LaneTag tab (/api/status "lanetag": true). Its settings live in
# <data>/lanetag-link.
def _mount_lanetag(app: web.Application, port: int) -> bool:
    try:
        from lanetag_link.store import Store
        from lanetag_link.web import make_app
    except ImportError:
        return False
    async def to_lanetag(request: web.Request) -> web.Response:
        raise web.HTTPFound("/lanetag/")
    # Before the sub-app: its prefix also takes /lanetag itself (no slash).
    app.router.add_get("/lanetag", to_lanetag)
    app.add_subapp("/lanetag/", make_app(Store(config.DATA_DIR / "lanetag-link"), port, embedded=True))
    log.info("LaneTag Link at /lanetag/")
    return True


async def start(sup) -> web.AppRunner:
    app = web.Application()
    app["sup"] = sup
    app["cameras"] = camera.Cameras(sup.session, sup.cfg.ffmpeg.binary)
    app["video"] = video.Video(sup)

    async def close_cameras(app: web.Application) -> None:
        await app["cameras"].close()
        await app["video"].close()
    app.on_cleanup.append(close_cameras)
    app.add_routes([
        web.get("/", front),
        web.get("/monitor", to_monitor),
        web.get("/monitor/", monitor),
        web.get("/tools/{tool}", tool_page),
        web.get("/tools/{tool}/", tool_page),
        web.get("/watch", to_main),
        web.get("/watch/", to_main),
        web.get("/api/status", status),
        web.get("/api/printers/{name}/snapshot.jpg", snapshot),
        web.post("/api/printers/{name}/ignore", ignore),
        web.post("/api/printers/{name}/unignore", unignore),
        web.post("/api/printers/{name}/detect", set_detect),
        web.get("/api/webcams", webcams),
        web.get("/api/camera.mjpg", camera_stream),
        web.get("/api/printers/{name}/flagged/{file}", flagged),
        web.get("/api/printers/{name}/flagged-info/{file}", flagged_info),
        web.get("/api/settings", get_settings),
        web.put("/api/settings", put_settings),
        web.post("/api/scan", scan),
        web.post("/api/test-notify", test_notify),
        web.post("/api/telegram/chats", telegram_chats),
        web.get("/files", to_files),
        web.get("/files/", files_page),
        web.get("/label", to_label),
        web.get("/label/", label_page),
        *training.routes(),
        *plugin.routes(),
        *storage.routes(),
        *camera.routes(),
        *remote.routes(),
        *video.routes(),
    ])
    app["lanetag"] = _mount_lanetag(app, sup.cfg.web.port)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", sup.cfg.web.port).start()
    log.info("web page on port %d", sup.cfg.web.port)
    return runner

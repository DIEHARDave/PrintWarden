"""The printer plugin (printwarden-klipper) talks to the server here.

POST /api/plugin/hello: the plugin says it is there (at Klipper start, after
pairing and after a setting change). Its live state is also read from
Moonraker (printer.printwarden) with every print-state poll, so the page is
right after a server restart too; the hello adds the plugin's address and
answers with what the server knows about the printer.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
import time

from aiohttp import web

from . import __version__

log = logging.getLogger(__name__)

MAX_BODY = 16384


def _same_host(host: str, remote: str) -> bool:
    """Does the printer's configured host (IP or name) point at the caller's address?"""
    if not remote:
        return False
    try:
        if ipaddress.ip_address(host) == ipaddress.ip_address(remote):
            return True
    except ValueError:
        pass
    try:
        return remote in {ai[4][0] for ai in socket.getaddrinfo(host, None)}
    except (OSError, UnicodeError):
        return False


def find_printer(sup, name: str, remote: str):
    """The detector for this plugin: by the name it was paired with, else by its address."""
    if name:
        det = sup.detector(name)
        if det is not None:
            return det
    for p in sup.cfg.printers:
        if _same_host(p.host, remote):
            return sup.detector(p.name)
    return None


async def hello(request: web.Request) -> web.Response:
    sup = request.app["sup"]
    if request.content_length and request.content_length > MAX_BODY:
        raise web.HTTPRequestEntityTooLarge(max_size=MAX_BODY, actual_size=request.content_length)
    try:
        body = await request.json()
    except ValueError:
        return web.json_response({"ok": False, "error": "body is not JSON"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"ok": False, "error": "body is not an object"}, status=400)
    name = str(body.get("printer_name") or "")
    remote = request.remote or ""
    det = await asyncio.to_thread(find_printer, sup, name, remote)
    if det is None:
        log.warning("plugin hello from %s (%r): no such printer", remote, name)
        return web.json_response({
            "ok": False, "error": "this printer is not on PrintWarden: add it, or pair with "
                                  "PRINTWARDEN_PAIR SERVER=... NAME=<name on PrintWarden>"},
            status=404)
    settings = body.get("settings") if isinstance(body.get("settings"), dict) else {}
    caps = body.get("capabilities") if isinstance(body.get("capabilities"), list) else []
    det.plugin_hello = {
        "t": time.time(), "remote": remote,
        "version": str(body.get("version", ""))[:40],
        "platform": str(body.get("platform", ""))[:40],
        "settings": {str(k)[:40]: str(v)[:40] for k, v in list(settings.items())[:20]},
        "capabilities": [str(c)[:40] for c in caps[:20]],
    }
    if not det.plugin_seen:
        det.event("plugin", f"Printer plugin {det.plugin_hello['version']} connected")
    det.plugin_seen = True
    log.info("%s: plugin %s (%s) said hello from %s", det.printer.name,
             det.plugin_hello["version"], det.plugin_hello["platform"], remote)
    return web.json_response({"ok": True, "server": "PrintWarden", "server_version": __version__,
                              "printer_name": det.printer.name})


# --- bed check at print start ---

BED_KEEP = 60            # gate frames kept per printer
GATE_SNAPSHOT_TIMEOUT = 8.0
# Test answers until the real empty-bed check exists: printer name -> result,
# set with POST /api/plugin/gate-test, kept in memory only
TEST_ANSWERS: dict[str, str] = {}
RESULTS = {
    # result: (action, message)
    "clear": ("continue", ""),
    "not_clear": ("pause", "The bed may not be clear."),
    "unsure": ("pause", "PrintWarden could not tell whether the bed is clear."),
    "off": ("continue", ""),
}


def bed_folder(sup, printer: str):
    return sup.cfg.detection.flagged_dir.parent / "bedcheck" / printer


async def gate(request: web.Request) -> web.Response:
    """The plugin asks, before a print starts, whether the bed is clear. It waits
    (holding the printer's G-code queue), so: answer fast, and anything that sends
    G-code (the console line of a notification) only after answering."""
    sup = request.app["sup"]
    try:
        body = await request.json()
    except ValueError:
        return web.json_response({"ok": False, "error": "body is not JSON"}, status=400)
    if not isinstance(body, dict):
        return web.json_response({"ok": False, "error": "body is not an object"}, status=400)
    det = await asyncio.to_thread(find_printer, sup, str(body.get("printer_name") or ""),
                                  request.remote or "")
    if det is None:
        return web.json_response({"ok": False, "error": "this printer is not on PrintWarden"},
                                 status=404)
    filename = str(body.get("file") or "")[:200]
    name = det.printer.name
    mode = det.printer.bed
    if mode == "off":
        det.gate_last = {"t": time.time(), "file": filename, "result": "off",
                         "action": "continue", "frame": ""}
        return web.json_response({"ok": True, "action": "continue", "result": "off",
                                  "message": "", "frame": ""})
    # The frame, kept for the empty-bed check to come (references, training)
    snap, frame = None, ""
    try:
        snap = await asyncio.wait_for(det.fetch_snapshot(), GATE_SNAPSHOT_TIMEOUT)
        frame = await asyncio.to_thread(_keep_frame, bed_folder(sup, name), snap.jpeg)
    except Exception as e:      # no camera: still answer
        log.warning("%s: bed check snapshot failed: %s", name, e)
    result = TEST_ANSWERS.get(name, "off")
    action, message = RESULTS[result]
    if name in TEST_ANSWERS:
        message = (message + " (PrintWarden test answer)").strip()
    alert_only = action == "pause" and mode == "alert"
    if alert_only:
        action = "continue"
    det.gate_last = {"t": time.time(), "file": filename, "result": result, "action": action,
                     "frame": frame}
    log.info("%s: bed check for %s: %s -> %s", name, filename or "?", result, action)
    if action == "pause":
        det.event("bedcheck", f"Print held before it started: {message}")
        # After answering: the console line would wait for the plugin's G-code queue
        asyncio.get_running_loop().call_later(0.5, lambda: asyncio.ensure_future(
            sup.notifier.send(det.mr, f"{name}: print held, check the bed",
                              f"{filename or 'The print'} is waiting to start. {message} "
                              "Start it from the printer or PrintWarden once the bed is clear.",
                              0xE8A33D, snap, console=False)))
    elif alert_only:
        det.event("bedcheck", f"Print started, bed check alert: {message}")
        asyncio.get_running_loop().call_later(0.5, lambda: asyncio.ensure_future(
            sup.notifier.send(det.mr, f"{name}: print started, check the bed",
                              f"{filename or 'The print'} is starting. {message} "
                              "The bed check is set to alert, so the print was not held.",
                              0x4096FF, snap, console=False)))
        message = message + " The print starts (bed check set to alert)."
    return web.json_response({"ok": True, "action": action, "result": result,
                              "message": message, "frame": frame})


def _keep_frame(folder, jpeg: bytes) -> str:
    folder.mkdir(parents=True, exist_ok=True)
    name = time.strftime("%Y%m%d_%H%M%S") + "_gate.jpg"
    (folder / name).write_bytes(jpeg)
    for old in sorted(folder.glob("*.jpg"))[:-BED_KEEP]:
        old.unlink(missing_ok=True)
    return name


async def gate_test(request: web.Request) -> web.Response:
    """Set the answer the bed check gives a printer (testing, until the real check
    exists): {"printer": name, "result": clear|not_clear|unsure|off}; off clears it."""
    sup = request.app["sup"]
    body = await request.json()
    name, result = str(body.get("printer", "")), str(body.get("result", "off"))
    if sup.detector(name) is None or result not in RESULTS:
        return web.json_response({"error": "printer and result (%s) needed" % ", ".join(RESULTS)},
                                 status=400)
    if result == "off":
        TEST_ANSWERS.pop(name, None)
    else:
        TEST_ANSWERS[name] = result
    return web.json_response({"ok": True, "answers": TEST_ANSWERS})


async def bed_action(request: web.Request) -> web.Response:
    """The page's buttons for a held print: start it, or drop it."""
    sup = request.app["sup"]
    det = sup.detector(request.match_info["name"])
    if det is None:
        raise web.HTTPNotFound(text="no such printer")
    what = request.match_info["what"]
    script = {"start": "PRINTWARDEN_BED_OK", "cancel": "PRINTWARDEN_CANCEL"}.get(what)
    if script is None:
        raise web.HTTPNotFound()
    try:
        await det.mr.post("/printer/gcode/script", script=script)
    except Exception as e:
        return web.json_response({"error": str(e)}, status=502)
    det.event("bedcheck", "Started from PrintWarden: bed is clear" if what == "start"
              else "Held print cancelled from PrintWarden")
    return web.json_response({"ok": True})


def routes() -> list:
    return [web.post("/api/plugin/hello", hello),
            web.post("/api/plugin/gate", gate),
            web.post("/api/plugin/gate-test", gate_test),
            web.post("/api/printers/{name}/bed/{what}", bed_action)]

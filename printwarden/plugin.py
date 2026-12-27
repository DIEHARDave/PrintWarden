"""The printer plugin (printwarden-klipper) talks to the server here.

POST /api/plugin/hello: the plugin says it is there (at Klipper start, after
pairing and after a setting change). Its live state is also read from
Moonraker (printer.printwarden) with every print-state poll, so the page is
right after a server restart too; the hello adds the plugin's address and
answers with what the server knows about the printer.
"""

from __future__ import annotations

import asyncio
import io
import ipaddress
import logging
import re
import socket
import time

from aiohttp import web

from . import __version__
from .bedcheck import BedStore, valid_area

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
# Test answers that replace the check for a printer: printer name -> result,
# set with POST /api/plugin/gate-test, kept in memory only
TEST_ANSWERS: dict[str, str] = {}
RESULTS = {
    # result: (action, message when the check gives none)
    "clear": ("continue", ""),
    "not_clear": ("pause", "The bed may not be clear."),
    "unsure": ("pause", "PrintWarden could not tell whether the bed is clear."),
    "no_reference": ("continue", ""),
    "off": ("continue", ""),
}
BOX_COLOR = (255, 77, 79)


def bed_folder(sup, printer: str):
    return sup.cfg.detection.flagged_dir.parent / "bedcheck" / printer


def bed_store(sup, printer: str) -> BedStore:
    return BedStore(bed_folder(sup, printer))


def _marked(snap, boxes, area):
    """The snapshot with what was found boxed in (and the bed area dashed), for the
    notification."""
    from PIL import Image, ImageDraw
    from .detect import Snapshot
    img = Image.open(io.BytesIO(snap.jpeg)).convert("RGB")
    w, h = img.size
    d = ImageDraw.Draw(img)
    lw = max(2, w // 300)
    if area:
        x0, y0, x1, y1 = area[0] * w, area[1] * h, area[2] * w, area[3] * h
        step = lw * 6
        for x in range(int(x0), int(x1), step * 2):
            d.line([(x, y0), (min(x + step, x1), y0)], fill=(255, 255, 255), width=lw)
            d.line([(x, y1), (min(x + step, x1), y1)], fill=(255, 255, 255), width=lw)
        for y in range(int(y0), int(y1), step * 2):
            d.line([(x0, y), (x0, min(y + step, y1))], fill=(255, 255, 255), width=lw)
            d.line([(x1, y), (x1, min(y + step, y1))], fill=(255, 255, 255), width=lw)
    for b in boxes:
        d.rectangle([b[0] * w - lw * 2, b[1] * h - lw * 2, b[2] * w + lw * 2, b[3] * h + lw * 2],
                    outline=BOX_COLOR, width=lw * 2)
    out = io.BytesIO()
    img.save(out, "JPEG", quality=85)
    return Snapshot(jpeg=out.getvalue(), taken=snap.taken)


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
    # stage: "start" = before the print starts (a "pause" answer holds it there);
    # anything else = PRINTWARDEN_CHECK during the start (a "stop" answer ends it).
    stage = str(body.get("stage") or "start")[:40]
    z, explicit = _float_or_none(body.get("z")), bool(body.get("explicit_z"))
    name = det.printer.name
    mode = det.printer.bed
    if mode == "off":
        det.gate_last = {"t": time.time(), "file": filename, "result": "off", "stage": stage,
                         "action": "continue", "frame": ""}
        return web.json_response({"ok": True, "action": "continue", "result": "off",
                                  "message": "", "frame": ""})
    # The frame, kept with the answer (the page shows it, false alarms can be checked)
    snap, frame = None, ""
    store = bed_store(sup, name)
    try:
        snap = await asyncio.wait_for(det.fetch_snapshot(), GATE_SNAPSHOT_TIMEOUT)
        frame = await asyncio.to_thread(_keep_frame, store.folder, snap.jpeg)
    except Exception as e:      # no camera: still answer
        log.warning("%s: bed check snapshot failed: %s", name, e)
    boxes, changed, refs, area = [], 0.0, 0, None
    if name in TEST_ANSWERS:
        result = TEST_ANSWERS[name]
        message = (RESULTS[result][1] + " (PrintWarden test answer)").strip()
    elif snap is None:
        result, message = "unsure", "PrintWarden got no camera picture, so the bed wasn't checked."
    else:
        try:
            area = store.area()
            chk = await asyncio.to_thread(store.check, snap.jpeg, z, explicit)
            result, message, boxes, changed, refs = (chk.result, chk.message, chk.boxes,
                                                     chk.changed, chk.refs)
        except Exception as e:
            log.warning("%s: bed check failed: %s", name, e)
            result, message = "unsure", f"The bed check failed ({e})."
    action = RESULTS[result][0]
    message = message or RESULTS[result][1]
    # During the start the print is already running: it can't wait (the rest of
    # the start macro would run), so it stops, whatever the bed setting
    alert_only = action == "pause" and mode == "alert" and stage == "start"
    if alert_only:
        action = "continue"
    elif action == "pause" and stage != "start":
        action = "stop"
    det.gate_last = {"t": time.time(), "file": filename, "result": result, "action": action,
                     "frame": frame, "message": message, "boxes": boxes, "changed": changed,
                     "refs": refs, "stage": stage, "z": z}
    log.info("%s: bed check (%s%s) for %s: %s -> %s (%d boxes, %.0f%% changed, %d empty-bed"
             " pictures)", name, stage, f", Z={z:g}" if z is not None else "", filename or "?",
             result, action, len(boxes), changed * 100, refs)
    if snap is not None and boxes:
        try:
            snap = await asyncio.to_thread(_marked, snap, boxes, area)
        except Exception as e:
            log.warning("%s: could not mark the bed picture: %s", name, e)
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
    elif action == "stop":
        det.event("bedcheck", f"Print stopped by the bed check ({stage}): {message}")
        asyncio.get_running_loop().call_later(0.5, lambda: asyncio.ensure_future(
            sup.notifier.send(det.mr, f"{name}: print stopped, check the bed",
                              f"{filename or 'The print'} was stopped during its start"
                              f"{f' (Z={z:g})' if z is not None else ''}. {message} "
                              "Clear the bed and start it again.",
                              0xE8A33D, snap, console=False)))
    return web.json_response({"ok": True, "action": action, "result": result,
                              "message": message, "frame": frame})


async def printer_ai(request: web.Request) -> web.Response:
    """The printer's own AI detection (Sovol M1D) saw something: the plugin tells us
    why (reason) and what it does about it (action: alert, or pause by the printer)."""
    sup = request.app["sup"]
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return web.json_response({"ok": False, "error": "body is not a JSON object"}, status=400)
    det = await asyncio.to_thread(find_printer, sup, str(body.get("printer_name") or ""),
                                  request.remote or "")
    if det is None:
        return web.json_response({"ok": False, "error": "this printer is not on PrintWarden"},
                                 status=404)
    task = asyncio.ensure_future(det.printer_ai_report(
        str(body.get("reason") or "")[:80], body.get("action") == "pause"))
    _reports.add(task)          # the loop itself keeps only a weak reference
    task.add_done_callback(_reports.discard)
    return web.json_response({"ok": True})


_reports: set = set()


def _float_or_none(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if -1000 < f < 10000 else None


async def bed_empty(request: web.Request) -> web.Response:
    """PRINTWARDEN_BED_EMPTY on the printer: the bed is clear (and at Z, when given):
    save the camera picture as an empty bed, with the plate's name."""
    sup = request.app["sup"]
    try:
        body = await request.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        return web.json_response({"ok": False, "error": "body is not a JSON object"}, status=400)
    det = await asyncio.to_thread(find_printer, sup, str(body.get("printer_name") or ""),
                                  request.remote or "")
    if det is None:
        return web.json_response({"ok": False, "error": "this printer is not on PrintWarden"},
                                 status=404)
    if det.state in ("printing", "paused"):
        return web.json_response({"ok": False, "error": "not during a print"}, status=409)
    plate = re.sub(r"[^\w .+-]", "", str(body.get("plate") or ""))[:40].strip()
    meta = {"source": "macro", "plate": plate or None, "z": _float_or_none(body.get("z"))}
    try:
        snap = await asyncio.wait_for(det.fetch_snapshot(), GATE_SNAPSHOT_TIMEOUT)
    except Exception as e:
        return web.json_response({"ok": False, "error": f"no camera picture: {e}"}, status=502)
    store = bed_store(sup, det.printer.name)
    ref = await asyncio.to_thread(store.add_ref, snap.jpeg, meta)
    n = len(store.refs())
    what = ", ".join(x for x in (plate, f"Z={meta['z']:g}" if meta["z"] is not None else "") if x)
    det.event("bedcheck", f"Empty-bed picture saved from the printer{f' ({what})' if what else ''}")
    log.info("%s: empty-bed picture from the printer: %s %s", det.printer.name, ref, meta)
    return web.json_response({"ok": True, "ref": ref, "refs": n, "area": store.area() is not None})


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


def _det(request):
    det = request.app["sup"].detector(request.match_info["name"])
    if det is None:
        raise web.HTTPNotFound(text="no such printer")
    return det


async def _learn_empty(sup, det, why: str) -> str:
    """Save what the camera sees now as an empty bed."""
    snap = await asyncio.wait_for(det.fetch_snapshot(), GATE_SNAPSHOT_TIMEOUT)
    name = await asyncio.to_thread(bed_store(sup, det.printer.name).add_ref, snap.jpeg,
                                   {"source": why})
    log.info("%s: empty-bed picture saved (%s): %s", det.printer.name, why, name)
    return name


async def bed_action(request: web.Request) -> web.Response:
    """The page's bed buttons. start / cancel: a held print (start also saves the
    camera view as an empty bed: whoever starts it says the bed is clear). empty:
    the bed is empty now, save the view. forget: drop the empty-bed pictures."""
    sup = request.app["sup"]
    det = _det(request)
    what = request.match_info["what"]
    if what == "empty":
        if det.state in ("printing", "paused"):
            return web.json_response({"error": "not during a print: the bed isn't empty"},
                                     status=409)
        try:
            ref = await _learn_empty(sup, det, "from the page")
        except Exception as e:
            return web.json_response({"error": f"no camera picture: {e}"}, status=502)
        det.event("bedcheck", "Empty-bed picture saved")
        return web.json_response({"ok": True, "ref": ref, **bed_info_dict(sup, det)})
    if what == "forget":
        n = await asyncio.to_thread(bed_store(sup, det.printer.name).forget)
        det.event("bedcheck", f"Empty-bed pictures removed ({n})")
        return web.json_response({"ok": True, **bed_info_dict(sup, det)})
    script = {"start": "PRINTWARDEN_BED_OK", "cancel": "PRINTWARDEN_CANCEL"}.get(what)
    if script is None:
        raise web.HTTPNotFound()
    if what == "start" and (det.plugin_status or {}).get("gate") == "held":
        # Before the start: the printer hasn't moved yet
        try:
            await _learn_empty(sup, det, "held print started from the page")
        except Exception as e:
            log.warning("%s: could not save the empty bed: %s", det.printer.name, e)
    try:
        await det.mr.post("/printer/gcode/script", script=script)
    except Exception as e:
        return web.json_response({"error": str(e)}, status=502)
    det.event("bedcheck", "Started from PrintWarden: bed is clear" if what == "start"
              else "Held print cancelled from PrintWarden")
    return web.json_response({"ok": True})


def bed_info_dict(sup, det) -> dict:
    store = bed_store(sup, det.printer.name)
    return {"refs": store.refs(), "meta": store.refs_meta(), "area": store.area(),
            "last": det.gate_last}


async def bed_info(request: web.Request) -> web.Response:
    sup = request.app["sup"]
    det = _det(request)
    return web.json_response(await asyncio.to_thread(bed_info_dict, sup, det))


async def bed_area(request: web.Request) -> web.Response:
    """{"area": [x0, y0, x1, y1] (0..1 of the picture) or null for the whole picture}."""
    sup = request.app["sup"]
    det = _det(request)
    try:
        body = await request.json()
    except ValueError:
        body = None
    area = body.get("area") if isinstance(body, dict) else "bad"
    if area is not None and not valid_area(area):
        return web.json_response({"error": "area must be [x0, y0, x1, y1] within 0..1, or null"},
                                 status=400)
    await asyncio.to_thread(bed_store(sup, det.printer.name).set_area, area)
    det.event("bedcheck", "Bed area set" if area else "Bed area cleared (whole picture)")
    return web.json_response({"ok": True, **bed_info_dict(sup, det)})


async def bed_view(request: web.Request) -> web.Response:
    """What the camera sees now (for drawing the bed area)."""
    det = _det(request)
    try:
        snap = await asyncio.wait_for(det.fetch_snapshot(), GATE_SNAPSHOT_TIMEOUT)
    except Exception as e:
        return web.json_response({"error": f"no camera picture: {e}"}, status=502)
    return web.Response(body=snap.jpeg, content_type="image/jpeg",
                        headers={"Cache-Control": "no-store"})


async def bed_image(request: web.Request) -> web.Response:
    """A saved picture: kind gate (a print start) or empty (an empty-bed picture)."""
    sup = request.app["sup"]
    det = _det(request)
    kind, file = request.match_info["kind"], request.match_info["file"]
    if (kind not in ("gate", "empty") or "/" in file or "\\" in file
            or not file.endswith(".jpg") or file.startswith(".")):
        raise web.HTTPNotFound()
    store = bed_store(sup, det.printer.name)
    path = (store.empty_dir if kind == "empty" else store.folder) / file
    if not path.is_file():
        raise web.HTTPNotFound()
    return web.FileResponse(path, headers={"Cache-Control": "max-age=86400"})


def routes() -> list:
    return [web.post("/api/plugin/hello", hello),
            web.post("/api/plugin/gate", gate),
            web.post("/api/plugin/gate-test", gate_test),
            web.post("/api/plugin/bed-empty", bed_empty),
            web.post("/api/plugin/printer-ai", printer_ai),
            web.get("/api/printers/{name}/bed", bed_info),
            web.put("/api/printers/{name}/bed/area", bed_area),
            web.get("/api/printers/{name}/bed/view", bed_view),
            web.get("/api/printers/{name}/bed/img/{kind}/{file}", bed_image),
            web.post("/api/printers/{name}/bed/{what}", bed_action)]

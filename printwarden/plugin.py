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


def routes() -> list:
    return [web.post("/api/plugin/hello", hello)]

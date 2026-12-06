"""/api/plugin/hello: matching a printer plugin to its printer."""

import asyncio
import types

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from printwarden import plugin
from printwarden.monitor import Detector


def make_sup(printers):
    dets = {}
    for name, host in printers:
        d = Detector.__new__(Detector)
        d.printer = types.SimpleNamespace(name=name, host=host)
        d.plugin_hello, d.plugin_seen, d.events = None, False, []
        d.event = lambda kind, text, d=d: d.events.append((kind, text))
        dets[name] = d
    return types.SimpleNamespace(
        cfg=types.SimpleNamespace(printers=[d.printer for d in dets.values()]),
        detector=dets.get), dets


async def call(sup, body):
    app = web.Application()
    app["sup"] = sup
    app.add_routes(plugin.routes())
    async with TestClient(TestServer(app)) as client:
        resp = await client.post("/api/plugin/hello", json=body)
        return resp.status, await resp.json()


def test_hello_by_name():
    sup, dets = make_sup([("AD5X-1", "10.0.1.198"), ("U1", "10.0.1.173")])
    status, data = asyncio.run(call(sup, {"printer_name": "U1", "version": "0.1.0", "platform": "snapmaker_u1",
                                          "settings": {"unreachable": "pause"}, "capabilities": ["status"]}))
    assert status == 200 and data["ok"] and data["printer_name"] == "U1"
    h = dets["U1"].plugin_hello
    assert h["version"] == "0.1.0" and h["settings"] == {"unreachable": "pause"}
    assert dets["U1"].events == [("plugin", "Printer plugin 0.1.0 connected")]


def test_hello_by_address():
    # The test client calls from 127.0.0.1
    sup, dets = make_sup([("AD5X-1", "10.0.1.198"), ("Local", "127.0.0.1")])
    status, data = asyncio.run(call(sup, {"version": "0.1.0"}))
    assert status == 200 and data["printer_name"] == "Local"


def test_hello_unknown():
    sup, _ = make_sup([("AD5X-1", "10.0.1.198")])
    status, data = asyncio.run(call(sup, {"printer_name": "Nope"}))
    assert status == 404 and not data["ok"]


def test_hello_bad_body():
    sup, _ = make_sup([("AD5X-1", "10.0.1.198")])
    assert asyncio.run(call(sup, ["x"]))[0] == 400

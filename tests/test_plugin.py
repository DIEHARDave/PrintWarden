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


# --- pairing from the server ---

from printwarden import config  # noqa: E402


class FakeMr:
    def __init__(self):
        self.posts = []

    async def post(self, path, **params):
        self.posts.append((path, params))
        return {}


def pairing_det(status, url="http://10.0.1.206:8095", name="AD5X-1"):
    d = Detector.__new__(Detector)
    d.printer = types.SimpleNamespace(name=name, host="10.0.1.198")
    d.cfg = types.SimpleNamespace(web=types.SimpleNamespace(url=url))
    d.plugin_status, d.pair_tried, d.mr = status, 0.0, FakeMr()
    d.events = []
    d.event = lambda kind, text: d.events.append(kind)
    d.log = __import__("logging").getLogger("t")
    return d


def pair(d, state="standby"):
    asyncio.run(d.maybe_pair(state))
    return d.mr.posts


def test_pair_when_not_paired():
    d = pairing_det({"version": "0.1.0", "paired": False})
    assert pair(d) == [("/printer/gcode/script",
                        {"script": 'PRINTWARDEN_PAIR SERVER=http://10.0.1.206:8095 NAME="AD5X-1"'})]
    assert pair(d) and len(d.mr.posts) == 1      # retried only after PAIR_RETRY


def test_no_pair_cases():
    ok = {"version": "0.1.0", "paired": True, "server": "http://10.0.1.206:8095", "printer_name": "AD5X-1"}
    assert pair(pairing_det(ok)) == []                                    # already ours
    assert pair(pairing_det({"version": "0.1.0", "paired": False}), "printing") == []
    assert pair(pairing_det({"version": "0.1.0", "paired": False}, url="")) == []
    assert pair(pairing_det(None)) == []                                  # no plugin
    other = {"version": "0.1.0", "paired": True, "server": "http://10.0.9.9:8095", "server_ok": True}
    assert pair(pairing_det(other)) == []                                 # another server, answering


def test_repair_wrong_name_or_dead_server():
    assert pair(pairing_det({"version": "0.1.0", "paired": True, "server": "http://10.0.1.206:8095",
                             "printer_name": "old"}))
    assert pair(pairing_det({"version": "0.1.0", "paired": True, "server": "http://10.0.9.9:8095",
                             "server_ok": False}))


def test_url_setting(tmp_path, monkeypatch):
    cfg = config.Config(printers=[], settings_file=tmp_path / "s.json")
    config.save_settings(cfg, {"printers": [], "web": {"url": "http://10.0.1.206:8095/"}})
    assert cfg.web.url == "http://10.0.1.206:8095" and config.server_url(cfg) == "http://10.0.1.206:8095"
    import pytest
    with pytest.raises(ValueError):
        config.apply_settings(cfg, {"printers": [], "web": {"url": "10.0.1.206"}})
    monkeypatch.setenv("PRINTWARDEN_URL", "http://pw.lan:8095")
    assert config.server_url(cfg) == "http://pw.lan:8095"


def test_learn_url_from_page(tmp_path):
    from printwarden import web as pwweb
    cfg = config.Config(printers=[], settings_file=tmp_path / "s.json")
    sup = types.SimpleNamespace(cfg=cfg)

    async def visit(host):
        app = web.Application()
        app["sup"] = sup
        app.add_routes([web.get("/", pwweb.monitor)])
        async with TestClient(TestServer(app)) as client:
            await client.get("/", headers={"Host": host})

    asyncio.run(visit("127.0.0.1:8095"))
    assert cfg.web.url == ""
    asyncio.run(visit("10.0.1.206:8095"))
    assert cfg.web.url == "http://10.0.1.206:8095"
    asyncio.run(visit("192.168.9.9:8095"))       # learned once, then kept
    assert cfg.web.url == "http://10.0.1.206:8095"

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
        d.printer = types.SimpleNamespace(name=name, host=host, bed="pause")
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


# --- bed check gate ---

def bed_jpeg(obj=False, light=1.0, seed=1):
    """A camera picture of a textured bed; obj puts a box on it, light scales brightness."""
    import io as _io
    import numpy as np
    from PIL import Image
    rng = np.random.default_rng(seed)
    a = np.full((360, 480), 90.0)
    a[180:, :] = 120 + rng.normal(0, 12, (180, 480))      # the bed: speckled
    a[40:80, 300:420] = 200                                # gantry, top right
    if obj:
        a[230:290, 150:210] = 230                          # a part left on the bed
        a[230:290, 150:152] = 20
    a = np.clip(a * light, 0, 255).astype(np.uint8)
    out = _io.BytesIO()
    Image.fromarray(a).convert("RGB").save(out, "JPEG", quality=90)
    return out.getvalue()


def gate_sup(tmp_path, snapshot_ok=True):
    from printwarden.detect import Snapshot
    sup, dets = make_sup([("AD5X-1", "10.0.1.198")])
    d = dets["AD5X-1"]
    d.gate_last = None
    d.state, d.plugin_status = "standby", None
    d.jpeg = bed_jpeg()

    async def fetch():
        if not snapshot_ok:
            raise OSError("no camera")
        return Snapshot(jpeg=d.jpeg, taken=0)
    d.fetch_snapshot = fetch
    d.mr = FakeMr()
    sent = []

    async def send(mr, title, text, color, snap, before=None, console=True):
        sent.append((title, console))
    sup.notifier = types.SimpleNamespace(send=send)
    sup.cfg.detection = types.SimpleNamespace(flagged_dir=tmp_path / "flagged")
    return sup, d, sent


async def gate_call(sup, path, body, wait=0.0):
    app = web.Application()
    app["sup"] = sup
    app.add_routes(plugin.routes())
    async with TestClient(TestServer(app)) as client:
        resp = await client.post(path, json=body)
        data = await resp.json()
        await asyncio.sleep(wait)
        return resp.status, data


def test_gate_default_continues(tmp_path):
    plugin.TEST_ANSWERS.clear()
    sup, d, sent = gate_sup(tmp_path)
    status, data = asyncio.run(gate_call(sup, "/api/plugin/gate", {"printer_name": "AD5X-1", "file": "cube.gcode"}))
    # No empty-bed picture yet: the print starts, with a note
    assert status == 200 and data["action"] == "continue" and data["result"] == "no_reference"
    assert "isn't set up" in data["message"]
    assert (tmp_path / "bedcheck" / "AD5X-1" / data["frame"]).read_bytes() == d.jpeg
    assert d.gate_last["file"] == "cube.gcode" and sent == []


def test_gate_test_answer_holds_and_notifies(tmp_path):
    plugin.TEST_ANSWERS.clear()
    sup, d, sent = gate_sup(tmp_path, snapshot_ok=False)
    status, _ = asyncio.run(gate_call(sup, "/api/plugin/gate-test", {"printer": "AD5X-1", "result": "not_clear"}))
    assert status == 200
    status, data = asyncio.run(gate_call(sup, "/api/plugin/gate", {"printer_name": "AD5X-1"}, wait=0.8))
    assert data["action"] == "pause" and data["result"] == "not_clear" and "test answer" in data["message"]
    assert data["frame"] == ""                       # no camera: still answered
    assert sent == [("AD5X-1: print held, check the bed", False)]   # no console line
    assert d.events[-1][0] == "bedcheck"
    asyncio.run(gate_call(sup, "/api/plugin/gate-test", {"printer": "AD5X-1", "result": "off"}))
    assert plugin.TEST_ANSWERS == {}
    assert asyncio.run(gate_call(sup, "/api/plugin/gate-test", {"printer": "AD5X-1", "result": "maybe"}))[0] == 400


def test_gate_bed_off_skips_check(tmp_path):
    plugin.TEST_ANSWERS.clear()
    sup, d, sent = gate_sup(tmp_path)
    d.printer.bed = "off"
    plugin.TEST_ANSWERS["AD5X-1"] = "not_clear"
    try:
        status, data = asyncio.run(gate_call(sup, "/api/plugin/gate", {"printer_name": "AD5X-1"}, wait=0.8))
    finally:
        plugin.TEST_ANSWERS.clear()
    assert data["action"] == "continue" and data["result"] == "off" and data["frame"] == ""
    assert sent == [] and not (tmp_path / "bedcheck").exists()


def test_gate_bed_alert_notifies_and_continues(tmp_path):
    plugin.TEST_ANSWERS.clear()
    sup, d, sent = gate_sup(tmp_path)
    d.printer.bed = "alert"
    plugin.TEST_ANSWERS["AD5X-1"] = "not_clear"
    try:
        status, data = asyncio.run(gate_call(sup, "/api/plugin/gate", {"printer_name": "AD5X-1"}, wait=0.8))
    finally:
        plugin.TEST_ANSWERS.clear()
    assert data["action"] == "continue" and data["result"] == "not_clear"
    assert "set to alert" in data["message"]
    assert sent == [("AD5X-1: print started, check the bed", False)]
    assert d.events[-1][0] == "bedcheck"


def test_bed_buttons(tmp_path):
    sup, d, _ = gate_sup(tmp_path)

    async def call(what):
        app = web.Application()
        app["sup"] = sup
        app.add_routes(plugin.routes())
        async with TestClient(TestServer(app)) as client:
            return (await client.post(f"/api/printers/AD5X-1/bed/{what}")).status
    assert asyncio.run(call("start")) == 200 and asyncio.run(call("cancel")) == 200
    assert asyncio.run(call("nope")) == 404
    assert [p[1]["script"] for p in d.mr.posts] == ["PRINTWARDEN_BED_OK", "PRINTWARDEN_CANCEL"]


# --- AI Monitor chips: POST /api/printers/{name}/detect ---

def test_chip_settings(tmp_path):
    from printwarden import config
    from printwarden import web as pwweb
    cfg = config.Config(printers=[config.parse_printer({"name": "AD5X-1", "host": "10.0.1.198",
                                                         "mode": "sync"})],
                        settings_file=tmp_path / "s.json")
    assert cfg.printers[0].bed == "pause" and cfg.printers[0].timelapse_on == "sync"
    applied = []
    sup = types.SimpleNamespace(cfg=cfg, apply=lambda: applied.append(1))

    async def post(body):
        app = web.Application()
        app["sup"] = sup
        app.add_routes([web.post("/api/printers/{name}/detect", pwweb.set_detect)])
        async with TestClient(TestServer(app)) as client:
            resp = await client.post("/api/printers/AD5X-1/detect", json=body)
            return resp.status

    assert asyncio.run(post({"bed": "alert"})) == 200 and cfg.printers[0].bed == "alert"
    assert asyncio.run(post({"bed": "maybe"})) == 400
    assert asyncio.run(post({"timelapse": "off"})) == 200 and cfg.printers[0].mode == "off"
    assert cfg.printers[0].timelapse_on == "sync"           # remembered
    assert asyncio.run(post({"timelapse": "on"})) == 200 and cfg.printers[0].mode == "sync"
    assert asyncio.run(post({"motion": "pause"})) == 200 and cfg.printers[0].motion == "pause"
    assert asyncio.run(post({"detect": "off"})) == 200 and cfg.printers[0].detect == "off"


# --- the empty-bed check ---

def test_compare_synthetic(tmp_path):
    from printwarden import bedcheck
    empty = [("e", bed_jpeg())]
    assert bedcheck.compare(bed_jpeg(), empty).result == "clear"
    assert bedcheck.compare(bed_jpeg(light=0.6), empty).result == "clear"     # room darker
    chk = bedcheck.compare(bed_jpeg(obj=True), empty)
    assert chk.result == "not_clear" and chk.boxes
    x0, y0, x1, y1 = chk.boxes[0]
    assert 0.25 <= x0 and x1 <= 0.5 and 0.55 <= y0 and y1 <= 0.85            # around the part
    # An area that leaves the part out
    assert bedcheck.compare(bed_jpeg(obj=True), empty, [0.5, 0.5, 1, 1]).result == "clear"
    assert bedcheck.compare(bed_jpeg(), []).result == "no_reference"
    # Another camera size: not comparable
    from PIL import Image
    import io as _io
    small = _io.BytesIO()
    Image.open(_io.BytesIO(bed_jpeg())).resize((240, 240)).save(small, "JPEG")
    assert bedcheck.compare(small.getvalue(), empty).result == "unsure"


def test_store(tmp_path):
    from printwarden import bedcheck
    store = bedcheck.BedStore(tmp_path / "AD5X-1")
    assert store.refs() == [] and store.area() is None
    import time as _t
    names = []
    for i in range(bedcheck.REF_KEEP + 2):
        names.append(store.add_ref(bed_jpeg(seed=i)))
        (store.empty_dir / names[-1]).rename(store.empty_dir / f"2026010{i:02d}_empty.jpg")
    assert len(store.refs()) <= bedcheck.REF_KEEP + 1
    store.add_ref(bed_jpeg())
    assert len(store.refs()) == bedcheck.REF_KEEP
    store.set_area([0.1, 0.5, 0.9, 1])
    assert store.area() == [0.1, 0.5, 0.9, 1]
    store.set_area(None)
    assert store.area() is None
    assert store.forget() == bedcheck.REF_KEEP and store.refs() == []
    for bad in ([0, 0, 1], [0.5, 0, 0.4, 1], [0, 0, 0.05, 0.05], "x", [0, 0, 2, 1]):
        assert not bedcheck.valid_area(bad)


def test_gate_with_empty_bed(tmp_path):
    from printwarden import bedcheck
    plugin.TEST_ANSWERS.clear()
    sup, d, sent = gate_sup(tmp_path)
    store = bedcheck.BedStore(tmp_path / "bedcheck" / "AD5X-1")
    store.add_ref(bed_jpeg())
    status, data = asyncio.run(gate_call(sup, "/api/plugin/gate", {"printer_name": "AD5X-1"}))
    assert data["result"] == "clear" and data["action"] == "continue" and sent == []
    d.jpeg = bed_jpeg(obj=True)
    status, data = asyncio.run(gate_call(sup, "/api/plugin/gate", {"printer_name": "AD5X-1"}, wait=0.8))
    assert data["result"] == "not_clear" and data["action"] == "pause"
    assert d.gate_last["boxes"] and d.gate_last["refs"] == 1
    assert sent == [("AD5X-1: print held, check the bed", False)]
    # No camera: unsure, held
    sup2, d2, _ = gate_sup(tmp_path, snapshot_ok=False)
    status, data = asyncio.run(gate_call(sup2, "/api/plugin/gate", {"printer_name": "AD5X-1"}, wait=0.8))
    assert data["result"] == "unsure" and data["action"] == "pause"


def test_bed_setup_endpoints(tmp_path):
    sup, d, _ = gate_sup(tmp_path)

    async def run(calls):
        app = web.Application()
        app["sup"] = sup
        app.add_routes(plugin.routes())
        out = []
        async with TestClient(TestServer(app)) as client:
            for method, path, body in calls:
                resp = await client.request(method, path, json=body)
                out.append((resp.status, await resp.read()))
        return out

    import json as _json
    base = "/api/printers/AD5X-1/bed"
    res = asyncio.run(run([("POST", base + "/empty", None), ("GET", base, None),
                           ("PUT", base + "/area", {"area": [0.1, 0.5, 0.9, 1.0]}),
                           ("PUT", base + "/area", {"area": [1, 1, 0, 0]}),
                           ("GET", base + "/view", None)]))
    assert res[0][0] == 200
    info = _json.loads(res[1][1])
    assert len(info["refs"]) == 1 and info["area"] is None
    assert _json.loads(res[2][1])["area"] == [0.1, 0.5, 0.9, 1.0]
    assert res[3][0] == 400
    assert res[4][0] == 200 and res[4][1] == d.jpeg
    ref = info["refs"][0]
    res = asyncio.run(run([("GET", f"{base}/img/empty/{ref}", None),
                           ("GET", f"{base}/img/empty/..%2Fx.jpg", None),
                           ("GET", f"{base}/img/other/{ref}", None)]))
    assert res[0] == (200, d.jpeg) and res[1][0] == 404 and res[2][0] == 404
    # Not during a print
    d.state = "printing"
    assert asyncio.run(run([("POST", base + "/empty", None)]))[0][0] == 409
    # Starting a held print saves the view as an empty bed
    d.state, d.plugin_status = "standby", {"gate": "held"}
    asyncio.run(run([("POST", base + "/start", None)]))
    res = asyncio.run(run([("GET", base, None)]))
    assert len(_json.loads(res[0][1])["refs"]) == 2
    assert d.mr.posts[-1][1]["script"] == "PRINTWARDEN_BED_OK"
    res = asyncio.run(run([("POST", base + "/forget", None)]))
    assert _json.loads(res[0][1])["refs"] == []


# --- PRINTWARDEN_BED_EMPTY and PRINTWARDEN_CHECK (pictures by bed height) ---

def test_pick_by_height(tmp_path):
    from printwarden import bedcheck
    store = bedcheck.BedStore(tmp_path / "p")
    a = store.add_ref(bed_jpeg(), {"source": "page"})                  # no height
    b = store.add_ref(bed_jpeg(), {"source": "macro", "plate": "PEI", "z": 120.0})
    c = store.add_ref(bed_jpeg(), {"source": "macro", "z": 50.0})
    assert store.meta(b) == {"source": "macro", "plate": "PEI", "z": 120.0}
    assert store.pick() == [a]                          # start, Z unknown
    assert store.pick(121.5) == [a, b]                  # start, homed near 120
    assert store.pick(120, explicit=True) == [b]        # PRINTWARDEN_CHECK Z=120
    assert store.pick(80, explicit=True) == []
    chk = store.check(bed_jpeg(), 80, True)
    assert chk.result == "no_reference" and "Z=80" in chk.message
    store.forget()
    assert not list(store.empty_dir.iterdir())          # pictures and labels gone


def test_gate_stage_check_stops(tmp_path):
    from printwarden import bedcheck
    plugin.TEST_ANSWERS.clear()
    sup, d, sent = gate_sup(tmp_path)
    d.printer.bed = "alert"          # mid-start checks stop whatever the setting
    store = bedcheck.BedStore(tmp_path / "bedcheck" / "AD5X-1")
    store.add_ref(bed_jpeg(), {"z": 120.0})
    d.jpeg = bed_jpeg(obj=True)
    body = {"printer_name": "AD5X-1", "stage": "check", "z": 120, "explicit_z": True}
    status, data = asyncio.run(gate_call(sup, "/api/plugin/gate", body, wait=0.8))
    assert data["result"] == "not_clear" and data["action"] == "stop"
    assert sent == [("AD5X-1: print stopped, check the bed", False)]
    assert d.gate_last["stage"] == "check" and d.gate_last["z"] == 120
    d.jpeg = bed_jpeg()
    status, data = asyncio.run(gate_call(sup, "/api/plugin/gate", body))
    assert data["result"] == "clear" and data["action"] == "continue"
    body["z"] = 60
    status, data = asyncio.run(gate_call(sup, "/api/plugin/gate", body))
    assert data["result"] == "no_reference" and data["action"] == "continue"
    assert "PRINTWARDEN_BED_EMPTY Z=60" in data["message"]


def test_bed_empty_from_printer(tmp_path):
    from printwarden import bedcheck
    sup, d, _ = gate_sup(tmp_path)
    body = {"printer_name": "AD5X-1", "plate": "Textured PEI<script>", "z": 120}
    status, data = asyncio.run(gate_call(sup, "/api/plugin/bed-empty", body))
    assert status == 200 and data["refs"] == 1
    store = bedcheck.BedStore(tmp_path / "bedcheck" / "AD5X-1")
    assert store.meta(data["ref"]) == {"source": "macro", "plate": "Textured PEIscript", "z": 120.0}
    d.state = "printing"
    assert asyncio.run(gate_call(sup, "/api/plugin/bed-empty", body))[0] == 409


class FakeMr:
    def __init__(self, fail=False):
        self.posts, self.fail = [], fail

    async def post(self, path, **params):
        if self.fail:
            from printwarden.moonraker import MoonrakerError
            raise MoonrakerError("POST " + path + ": 404")
        self.posts.append((path, params))
        return {}


def screen_detector(status, fail=False):
    d = Detector.__new__(Detector)
    d.plugin_status, d.mr = status, FakeMr(fail)
    d.log = types.SimpleNamespace(warning=lambda *a: None)
    return d


def test_alert_goes_to_the_screen_when_it_holds_the_lease():
    d = screen_detector({"version": "0.1.0", "screen": "helixscreen"})
    shown = asyncio.run(d.to_screen("paused", "Print paused: likely failure", "cube at 40%",
                                    0xD83C3E, paused=True))
    assert shown is True
    path, params = d.mr.posts[0]
    assert path == "/printer/printwarden/alert"
    assert params["severity"] == "error" and params["paused"] == "1"
    assert params["title"] == "Print paused: likely failure"


def test_alert_stays_on_the_console_without_a_screen():
    for status in (None, {"version": "0.1.0", "screen": ""}):
        d = screen_detector(status)
        assert asyncio.run(d.to_screen("warning", "Possible print failure", "x",
                                       0xE8A33D, paused=False)) is False
        assert d.mr.posts == []
    d = screen_detector({"version": "0.1.0", "screen": "helixscreen"}, fail=True)
    assert asyncio.run(d.to_screen("warning", "Possible print failure", "x",
                                   0xE8A33D, paused=False)) is False


def test_pegboard_front_page(tmp_path):
    """/ opens Pegboard; the full page is at /monitor/ with <base href="/">;
    the tools are served at their site paths; Lite goes to /monitor/."""
    from printwarden import web as pwweb
    cfg = config.Config(printers=[], settings_file=tmp_path / "s.json")
    sup = types.SimpleNamespace(cfg=cfg)

    async def run():
        app = web.Application()
        app["sup"] = sup
        app.add_routes([web.get("/", pwweb.front), web.get("/monitor", pwweb.to_monitor),
                        web.get("/monitor/", pwweb.monitor), web.get("/tools/{tool}", pwweb.tool_page),
                        web.get("/tools/{tool}/", pwweb.tool_page)])
        out = {}
        async with TestClient(TestServer(app)) as client:
            for path in ("/tools/pegboard/", "/tools/pegboard/?x=1", "/tools/pegboard", "/monitor",
                         "/tools/printwarden-lite/?embed", "/tools/nope/"):
                r = await client.get(path, allow_redirects=False)
                out[path] = (r.status, r.headers.get("Location"))
            for t in pwweb.TOOL_PAGES:
                r = await client.get(f"/tools/{t}/")
                out[t] = (r.status, "<!doctype html" in (await r.text()).lower())
            r = await client.get("/")
            front = await r.text()
            out["front"] = (r.status, "<title>PrintWarden</title>" in front, "const TOOLS" in front,
                            '<meta name="printwarden"' in front)
            r = await client.get("/monitor/")
            out["monitor"] = '<base href="/">' in await r.text()
        return out

    out = asyncio.run(run())
    assert out["front"] == (200, True, True, True)    # the front page itself, named PrintWarden, marked as ours
    assert out["/tools/pegboard/"] == (302, "/")       # its old address
    assert out["/tools/pegboard/?x=1"] == (302, "/?x=1")
    assert out["/tools/pegboard"] == (302, "/")
    assert out["/monitor"] == (302, "/monitor/")
    assert out["/tools/printwarden-lite/?embed"] == (302, "/monitor/?embed")
    assert out["/tools/nope/"][0] == 404
    for t in pwweb.TOOL_PAGES:
        assert out[t] == (200, True), t
    assert out["monitor"] is True

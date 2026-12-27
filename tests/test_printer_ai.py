"""The printer's own AI detection (Sovol M1D) through the printer plugin: the report
endpoint, what it saves and sends, and the setting that goes to the plugin."""

import asyncio
import json
import logging
import time
import types

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from printwarden import config, plugin
from printwarden.detect import Snapshot
from printwarden.monitor import Detector

URL = "http://10.0.1.206:8095"


class FakeMr:
    def __init__(self):
        self.posts = []

    async def post(self, path, **params):
        self.posts.append((path, params))
        return {}


class FakeNotifier:
    def __init__(self):
        self.sent = []

    async def send(self, mr, title, text, color, snap, before=None, console=True):
        self.sent.append((title, text, snap, console))


def make_det(tmp_path, mode="alert", have="off"):
    d = Detector.__new__(Detector)
    d.printer = types.SimpleNamespace(name="M1D", host="127.0.0.1", printer_ai=mode)
    d.cfg = types.SimpleNamespace(web=types.SimpleNamespace(url=URL),
                                  detection=types.SimpleNamespace(flagged_dir=tmp_path))
    d.plugin_status = {"version": "0.1.2", "printer_ai": "sovol", "server": URL, "screen": "",
                       "settings": {"printer_ai": have}}
    d.mr, d.notifier, d.log = FakeMr(), FakeNotifier(), logging.getLogger("t")
    d.snap = Snapshot(jpeg=b"\xff\xd8x", taken=time.time(), size=(1280, 720), boxes=[])
    d.fault_boxes, d.ignored, d.filename, d.progress = [], False, "part.gcode", 0.4
    d.layer, d.layers, d.extrude_s, d.ai_sync_tried = 3, 100, 50.0, -1e9
    d.noodle_on, d.noodle_main = None, False
    d.events = []
    d.event = lambda kind, text, **kw: d.events.append((kind, text))
    return d


def saved(tmp_path):
    return [json.loads(p.read_text()) for p in (tmp_path / "M1D").glob("*.json")]


def report(det, body):
    async def run():
        app = web.Application()
        app["sup"] = types.SimpleNamespace(cfg=types.SimpleNamespace(printers=[det.printer]),
                                           detector={"M1D": det}.get)
        app.add_routes(plugin.routes())
        async with TestClient(TestServer(app)) as client:
            resp = await client.post("/api/plugin/printer-ai", json=body)
            await asyncio.gather(*plugin._reports)
            return resp.status, await resp.json()
    return asyncio.run(run())


def test_alert(tmp_path):
    d = make_det(tmp_path)
    assert report(d, {"printer_name": "M1D", "reason": "classification_4_of_5",
                      "action": "alert"}) == (200, {"ok": True})
    (title, text, snap, console), = d.notifier.sent
    assert title == "M1D: Printer's own AI detection: spaghetti"
    assert "4 of 5 pictures" in text and "goes on" in text and snap is d.snap and not console
    info, = saved(tmp_path)
    assert info["reported_by"] == "printer_ai" and info["printer_ai"]["label"] == "spaghetti"
    assert d.mr.posts == []              # the server itself never pauses for this


def test_pause_and_not_recognized(tmp_path):
    d = make_det(tmp_path, "pause")
    report(d, {"printer_name": "M1D", "reason": "seg_failed_4_consecutive", "action": "pause"})
    title, text = d.notifier.sent[0][:2]
    assert "paused the print: view not recognized" in title and "goes on" not in text
    assert saved(tmp_path)[0]["printer_ai"]["label"] == "other"


def test_ignored_print_stays_quiet_but_a_pause_is_told(tmp_path):
    d = make_det(tmp_path)
    d.ignored = True
    report(d, {"printer_name": "M1D", "action": "alert"})
    assert d.notifier.sent == [] and len(saved(tmp_path)) == 1
    report(d, {"printer_name": "M1D", "action": "pause"})
    assert len(d.notifier.sent) == 1


def test_notifies_without_a_picture(tmp_path):
    d = make_det(tmp_path)
    d.snap = None

    async def no_camera():
        raise OSError("no camera")
    d.fetch_snapshot = no_camera
    report(d, {"printer_name": "M1D", "action": "alert"})
    assert d.notifier.sent[0][2] is None


def test_bad_body_and_unknown_printer(tmp_path):
    d = make_det(tmp_path)
    assert report(d, ["x"])[0] == 400
    d.printer.host = "10.0.9.9"
    assert report(d, {"printer_name": "Nope"})[0] == 404


def test_u1_report_is_saved_and_sent_once(tmp_path):
    d = make_det(tmp_path)
    d.printer_ai_seen = None
    exc = {"id": 532, "code": 2, "message": "noodle"}
    asyncio.run(d.check_printer_ai(exc))
    asyncio.run(d.check_printer_ai(exc))
    info, = saved(tmp_path)
    assert info["printer_ai"] == {"id": 532, "code": 2, "message": "noodle", "name": "noodle",
                                  "label": "spaghetti"}
    (title, _, snap, console), = d.notifier.sent
    assert title == "M1D: Printer's own AI detection paused the print: noodle"
    assert snap is d.snap and not console


def u1(tmp_path, main=True, noodle=True):
    d = make_det(tmp_path)
    d.plugin_status["printer_ai"] = ""
    d.noodle_on, d.noodle_main = main and noodle, main
    return d


def chip(det, mode):
    from printwarden import web as pwweb

    async def run():
        app = web.Application()
        app["sup"] = types.SimpleNamespace(cfg=None, detector={"M1D": det}.get)
        app.add_routes([web.post("/api/printers/{name}/detect", pwweb.set_detect)])
        async with TestClient(TestServer(app)) as client:
            return (await client.post("/api/printers/M1D/detect", json={"printer_ai": mode})).status
    return asyncio.run(run())


def test_u1_chip_switches_the_printer(tmp_path):
    d = u1(tmp_path)
    assert d.printer_ai_kind() == "snapmaker" and d.printer_ai_mode() == "pause"
    assert chip(d, "alert") == 400 and d.mr.posts == []      # it always pauses
    assert chip(d, "off") == 200 and d.printer_ai_mode() == "off"
    assert chip(d, "pause") == 200 and d.printer_ai_mode() == "pause"
    path = "/printer/defect_detection/config"
    assert d.mr.posts == [(path, {"noodle_enable:int": 0}), (path, {"noodle_enable:int": 1})]


def test_u1_main_switch_goes_on_when_needed(tmp_path):
    d = u1(tmp_path, main=False)
    assert d.printer_ai_mode() == "off"
    assert chip(d, "pause") == 200
    assert d.mr.posts[0][1] == {"noodle_enable:int": 1, "main_enable:int": 1}


def test_kind_and_mode_of_the_others(tmp_path):
    d = make_det(tmp_path)
    assert d.printer_ai_kind() == "sovol" and d.printer_ai_mode() == "alert"
    d.plugin_status = None
    assert d.printer_ai_kind() == ""


def test_setting_goes_to_the_plugin(tmp_path):
    d = make_det(tmp_path)
    asyncio.run(d.sync_printer_ai("standby"))
    assert d.mr.posts == [("/printer/gcode/script", {"script": "PRINTWARDEN_SET PRINTER_AI=alert"})]
    asyncio.run(d.sync_printer_ai("standby"))
    assert len(d.mr.posts) == 1          # not again at once


@pytest.mark.parametrize("change", [
    {"settings": {"printer_ai": "alert"}}, {"printer_ai": ""}, {"printer_ai": None},
    {"server": "http://10.0.9.9:8095"}])
def test_setting_not_sent(tmp_path, change):
    d = make_det(tmp_path)
    d.plugin_status.update(change)
    asyncio.run(d.sync_printer_ai("standby"))
    assert d.mr.posts == []


def test_setting_waits_for_the_start_macro(tmp_path):
    d = make_det(tmp_path)
    d.layer = 0
    asyncio.run(d.sync_printer_ai("printing"))
    assert d.mr.posts == []
    d.layer = 1
    asyncio.run(d.sync_printer_ai("printing"))
    assert len(d.mr.posts) == 1


def test_config():
    p = config.parse_printer({"name": "M1D", "host": "10.0.1.132"})
    assert p.printer_ai == "alert"
    q = config.parse_printer({"name": "M1D", "host": "10.0.1.132", "printer_ai": "pause"})
    assert p.timelapse_key() == q.timelapse_key()     # no timelapse restart for this
    with pytest.raises(ValueError):
        config.parse_printer({"name": "M1D", "host": "10.0.1.132", "printer_ai": "1"})

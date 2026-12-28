"""Watch printing printers through their webcam and act on likely failures."""

import asyncio
import json
import logging
import re
import time
from datetime import datetime
from collections import deque
from pathlib import Path

import aiohttp

from . import detect, faults, motion, notify, training
from .bedcheck import BedStore
from .config import Config, Printer, server_url
from .detect import ESCALATING_FACTOR, Model, Prediction, PredictionStore, Snapshot
from .moonraker import Moonraker, MoonrakerError

SNAPSHOT_TIMEOUT = aiohttp.ClientTimeout(total=15)
WEBCAM_REFRESH = 600
HISTORY = 360          # score points kept for the page (1 h at 10 s)
IDLE_POLL = 15         # print-state poll while not printing
ACTIVE = ("printing", "paused")
PRINTER_AI_SYNC_RETRY = 30   # seconds between tries to send the printer_ai setting to the plugin
PAIR_RETRY = 60        # seconds between pairing attempts (a first one can land during startup macros)
# Moved-part checks start once something is on the plate, not at job start
# (heating, probing and purging can take many minutes, e.g. on the U1):
MOTION_LAYER = 2       # ... from this layer on (slicer layer info, SET_PRINT_STATS_INFO)
MOTION_EXTRUDE_S = 240  # ... or, without layer info, after this long of Klipper print_duration

# The printer's own AI camera detection (Snapmaker U1 defect_detection): it pauses the
# print and sets print_stats.exception to id 532 with one of these codes. code: (what the
# printer calls it, the AI Training problem type it most likely is)
PRINTER_AI_ID = 532
PRINTER_AI_CODES = {
    1: ("dirty bed", "other"),
    2: ("noodle", "spaghetti"),
    3: ("residue", "other"),
    4: ("dirty nozzle", "blob"),
}
PRINTER_AI_FRAME_AGE = 60   # our last frame is used if it is at most this old, else a fresh one


def snapshot_url(printer: Printer, cam: dict) -> str:
    url = cam.get("snapshot_url") or ""
    if url.startswith(("http://", "https://")):
        return url
    if not url.startswith("/"):
        url = "/" + url
    return f"http://{printer.host}{url}"


def stream_url(printer: Printer, cam: dict | None) -> str:
    """MJPEG stream the browser can show in an <img>, or "" if the camera has none.
    camera-streamer lists its WebRTC page; the same server also serves stream.mjpg."""
    if not cam:
        return ""
    url = cam.get("stream_url") or ""
    service = cam.get("service") or ""
    if service.startswith("webrtc-camerastreamer") and url.rstrip("/").endswith("/webrtc"):
        url = url.rstrip("/")[:-len("webrtc")] + "stream.mjpg"
    elif service not in ("mjpegstreamer", "mjpegstreamer-adaptive", "uv4l-mjpeg") or not url:
        return ""
    return snapshot_url(printer, {"snapshot_url": url})


def pick_webcam(cams: list[dict], wanted: str) -> dict | None:
    usable = [c for c in cams if c.get("enabled", True) and c.get("snapshot_url")
              and c.get("service") != "iframe"]
    if wanted:
        return next((c for c in usable if c.get("name") == wanted), None)
    return usable[0] if usable else None


class Notifier:
    def __init__(self, cfg: Config, session: aiohttp.ClientSession):
        self.cfg = cfg
        self.session = session
        self.log = logging.getLogger("notify")

    def channels(self) -> list[str]:
        """The alert channels that are set up, besides the printer console."""
        n = self.cfg.notify
        return [name for name, on in (("discord", n.discord_webhook),
                                      ("telegram", n.telegram_token and n.telegram_chat),
                                      ("email", n.email_to and n.smtp_host)) if on]

    async def send(self, mr: Moonraker | None, title: str, text: str, color: int,
                   snap: Snapshot | None, before: bytes | None = None,
                   console: bool = True) -> dict[str, str]:
        """Sends the alert everywhere it is set up, all at once. Returns each channel's
        result: "" when sent, else what went wrong (also logged)."""
        if self.cfg.notify.console and console and mr is not None:
            msg = f"{title}: {text}".replace('"', "'").replace("\n", " ")
            try:
                # echo, not error: an error line ("!! ...") during a pause makes HelixScreen open a
                # sticky "Printer Error" pop-up that stays after the print is resumed elsewhere.
                # The printer plugin (printwarden-klipper) shows the real alert on the screen.
                await mr.post("/printer/gcode/script", script=f'RESPOND TYPE=echo MSG="{msg}"')
            except (MoonrakerError, aiohttp.ClientError, asyncio.TimeoutError) as e:
                self.log.debug("%s: console message failed: %s", mr.printer.name, e)
        images = []
        if snap is not None:
            images.append(("snapshot", snap.jpeg, ""))
        if before is not None:
            images.append(("before", before, "A few minutes earlier"))
        senders = {"discord": lambda: self.discord(title, text, color, snap, before),
                   "telegram": lambda: self.telegram(title, text, images),
                   "email": lambda: self.email(title, text, images)}
        names = self.channels()
        results = await asyncio.gather(*(senders[name]() for name in names),
                                       return_exceptions=True)
        out = {}
        for name, res in zip(names, results):
            if isinstance(res, BaseException):
                res = f"{type(res).__name__}: {res}"
            if res:
                self.log.warning("%s alert failed: %s", name.capitalize(), res)
            out[name] = res
        return out

    async def telegram(self, title: str, text: str, images: list) -> str:
        n = self.cfg.notify
        return await notify.send_telegram(self.session, n.telegram_token, n.telegram_chat,
                                          title, text, images)

    async def email(self, title: str, text: str, images: list) -> str:
        n = self.cfg.notify
        try:
            msg = notify.build_email(n.email_from or n.smtp_user, notify.addresses(n.email_to),
                                     title, text, images)
            await asyncio.to_thread(notify.send_email, n.smtp_host, n.smtp_port,
                                    n.smtp_security, n.smtp_user, n.smtp_password, msg)
        except Exception as e:      # smtplib, socket, TLS and header errors alike
            return notify.email_error(e)
        return ""

    async def discord(self, title: str, text: str, color: int, snap: Snapshot | None,
                      before: bytes | None) -> str:
        hook = self.cfg.notify.discord_webhook
        embed = {"title": title, "description": text, "color": color}
        embeds = [embed]
        form = aiohttp.FormData()
        if snap is not None:
            embed["image"] = {"url": "attachment://snapshot.jpg"}
            form.add_field("files[0]", snap.jpeg, filename="snapshot.jpg",
                           content_type="image/jpeg")
        if before is not None:
            embeds.append({"description": "A few minutes earlier", "color": color,
                           "image": {"url": "attachment://before.jpg"}})
            form.add_field("files[1]", before, filename="before.jpg",
                           content_type="image/jpeg")
        form.add_field("payload_json", json.dumps({"username": "PrintWarden",
                                                   "embeds": embeds}),
                       content_type="application/json")
        try:
            async with self.session.post(hook, data=form,
                                         timeout=aiohttp.ClientTimeout(total=30)) as resp:
                if resp.status >= 300:
                    return f"HTTP {resp.status} {(await resp.text())[:200]}"
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            return type(e).__name__ if not str(e) else f"{type(e).__name__}: {e}"
        return ""


class Detector:
    """One printer: polls print state, grabs snapshots, scores them, alerts/pauses."""

    def __init__(self, printer: Printer, cfg: Config, session: aiohttp.ClientSession,
                 model: Model, store: PredictionStore, notifier: Notifier,
                 fault_model: faults.FaultModel | None = None):
        self.printer = printer
        self.cfg = cfg
        self.session = session
        self.model = model
        self.store = store
        self.notifier = notifier
        self.mr = Moonraker(printer, session)
        self.log = logging.getLogger(f"{printer.name}.detect")
        self.pred: Prediction = store.get(printer.name)
        self.state = ""
        self.filename = ""
        self.progress = 0.0
        self.online = False
        self.error = ""
        self.cams: list[dict] = []
        self.cams_at = 0.0
        self.snap: Snapshot | None = None
        self.history: deque = deque(maxlen=HISTORY)
        self.ignored = False
        self.warned = False
        self.failed = False
        self.paused_by_us = False
        self.events: deque = deque(maxlen=20)
        self.infer_seconds = 0.0
        self.motion = motion.MotionWatch()
        self.moved = False
        self.pos: tuple[float, float] | None = None
        self.layer: int | None = None      # current / total layer from the slicer, None if unknown
        self.layers: int | None = None
        self.extrude_s = 0.0               # Klipper print_duration (counts from the first extrusion)
        self.motion_open = False           # the plate has a print on it: moved-part checks run
        # Problem-type model (trial): current boxes, checks in a row per type, types alerted
        self.faults = fault_model
        self.fault_boxes: list[dict] = []
        self.fault_streak: dict[str, int] = {}
        self.fault_alerted: set[str] = set()
        self.fault_seconds = 0.0
        self.print_started = 0.0    # when the current (or last) print started; 0 = unknown
        self.printer_ai_seen: tuple | None = None   # the printer's own AI report already saved
        # Snapmaker U1: is its noodle detection on? None = not a U1. The printer keeps this
        # one (its touchscreen changes it too), so the page shows and changes it there.
        self.noodle_on: bool | None = None
        self.noodle_main: bool = False     # the switch over all of the U1's detections
        # Printer plugin (printwarden-klipper): its state from Moonraker (None = not
        # installed), and its last hello to /api/plugin/hello
        self.plugin_status: dict | None = None
        self.plugin_hello: dict | None = None
        self.plugin_seen = False
        self.gate_last: dict | None = None      # the last bed check at a print start
        self.pair_tried = 0.0
        self.ai_sync_tried = 0.0
        self.wake = asyncio.Event()

    # --- printer access ---

    async def webcams(self, refresh: bool = False) -> list[dict]:
        if refresh or not self.cams or time.monotonic() - self.cams_at > WEBCAM_REFRESH:
            self.cams = (await self.mr.get("/server/webcams/list"))["webcams"]
            self.cams_at = time.monotonic()
        return self.cams

    async def fetch_snapshot(self) -> Snapshot:
        cam = pick_webcam(await self.webcams(), self.printer.webcam)
        if cam is None:
            raise MoonrakerError("no webcam with snapshots" + (
                f" named {self.printer.webcam!r}" if self.printer.webcam else ""))
        async with self.session.get(snapshot_url(self.printer, cam), headers=self.mr.headers,
                                    timeout=SNAPSHOT_TIMEOUT) as resp:
            resp.raise_for_status()
            data = await resp.read()
        if not data.startswith(b"\xff\xd8"):
            raise MoonrakerError("webcam snapshot is not a JPEG")
        return Snapshot(jpeg=data, taken=time.time())

    async def poll_state(self) -> None:
        stats = await self.mr.get("/printer/objects/query",
                                  print_stats="state,filename,total_duration,print_duration,info,exception",
                                  virtual_sdcard="progress", toolhead="position",
                                  defect_detection="main_enable,noodle",
                                  printwarden="version,platform,paired,server,printer_name,server_ok,"
                                              "last_error,gate,gate_message,gate_result,settings,"
                                              "screen,printer_ai")
        st = stats["status"]
        pos = st.get("toolhead", {}).get("position") or []
        self.pos = (float(pos[0]), float(pos[1])) if len(pos) >= 2 else None
        new = st.get("print_stats", {}).get("state", "")
        self.filename = st.get("print_stats", {}).get("filename", "") or self.filename
        self.progress = float(st.get("virtual_sdcard", {}).get("progress") or 0)
        self.print_duration = float(st.get("print_stats", {}).get("total_duration") or 0)
        self.extrude_s = float(st.get("print_stats", {}).get("print_duration") or 0)
        info = st.get("print_stats", {}).get("info") or {}
        self.layer = info.get("current_layer") if isinstance(info.get("current_layer"), int) else None
        self.layers = info.get("total_layer") if isinstance(info.get("total_layer"), int) else None
        pw = st.get("printwarden") or {}
        # Klipper answers an unknown object with nulls: no version = no plugin
        self.plugin_status = pw if pw.get("version") else None
        await self.maybe_pair(new)
        await self.sync_printer_ai(new)
        old, self.state = self.state, new
        dd = st.get("defect_detection") or {}
        if isinstance(dd.get("noodle"), dict):
            self.noodle_main = bool(dd.get("main_enable"))
            self.noodle_on = self.noodle_main and bool(dd["noodle"].get("enable"))
        else:
            self.noodle_on = None
        await self.check_printer_ai(st.get("print_stats", {}).get("exception"))
        if old == new:
            return
        self.log.info("print state %s -> %s", old or "unknown", new)
        if new == "printing" and old not in ACTIVE:
            self.new_print()
        elif new == "printing" and old == "paused":
            # Things may have been moved by hand while paused: new reference.
            self.motion.reset()
            if self.warned or self.failed or self.moved:
                # Resumed after an alert: the person looked and decided to carry on.
                self.pred.reset_print()
                self.warned = self.failed = self.paused_by_us = self.moved = False
                self.fault_streak.clear()
                self.fault_alerted.clear()
                self.event("resumed", "Resumed; watching again after a short grace period")

    def new_print(self) -> None:
        # Klipper's total_duration counts from the real start, also when this app
        # (re)started in the middle of a print
        self.print_started = time.time() - getattr(self, "print_duration", 0.0)
        self.pred.reset_print()
        self.history.clear()
        self.ignored = self.warned = self.failed = self.paused_by_us = self.moved = False
        self.motion.reset()
        self.motion_open = False
        self.fault_boxes, self.fault_streak, self.fault_alerted = [], {}, set()
        self.event("start", f"Print started: {self.filename}")

    def extruding(self) -> bool:
        """Has the print itself started? Heat-up and PRINT_START already count as "printing" in
        Klipper, so the failure models wait for layer 1 (slicer layer info), or without it for
        Klipper's print_duration, which only starts counting at the first extrusion."""
        if self.layers:
            return (self.layer or 0) >= 1
        return self.extrude_s > 0

    def motion_ready(self) -> bool:
        """Is there a print on the plate yet? Layer info when the slicer sends it, else time extruding."""
        if self.layers:
            return (self.layer or 0) >= MOTION_LAYER
        return self.extrude_s >= MOTION_EXTRUDE_S

    def event(self, kind: str, text: str, **extra) -> None:
        self.events.appendleft({"t": time.time(), "kind": kind, "text": text, **extra})

    # --- loop ---

    async def run(self) -> None:
        while True:
            try:
                await self.poll_state()
                self.online = True
                self.error = ""        # reached the printer: an old connection error is over
                if self.state == "printing" and (self.printer.detect != "off"
                                                 or self.printer.motion != "off"):
                    await self.check()
                    self.error = ""
                wait = self.cfg.detection.interval if self.state in ACTIVE else IDLE_POLL
            except asyncio.CancelledError:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError, MoonrakerError, OSError) as e:
                msg = str(e) or type(e).__name__
                if msg != self.error:
                    self.log.warning("%s", msg)
                self.error = msg
                self.online = not isinstance(e, (aiohttp.ClientConnectorError,
                                                 asyncio.TimeoutError))
                wait = IDLE_POLL
            except Exception as e:
                self.log.exception("detector error")
                self.error = str(e)
                wait = IDLE_POLL
            self.wake.clear()
            try:
                await asyncio.wait_for(self.wake.wait(), wait)
            except asyncio.TimeoutError:
                pass

    async def check(self) -> None:
        snap = await self.fetch_snapshot()
        boxes, size, secs = await self.model.detect(snap.jpeg)
        snap.boxes, snap.size = boxes, size
        self.snap = snap
        self.infer_seconds = secs
        started = self.extruding()
        if started:
            self.pred.update(sum(b["conf"] for b in boxes))
            self.store.put(self.printer.name, self.pred)
            self.history.append((round(snap.taken), round(self.pred.normalized(
                self.printer.sensitivity), 3)))
        else:
            snap.boxes = []     # heat-up / start macro: nothing printed to judge yet
        sens = self.printer.sensitivity
        mres = None
        if self.printer.motion != "off" and not self.motion_open:
            if self.motion_ready():
                self.motion_open = True
                self.motion.reset(now=snap.taken)     # the reference is the printed plate, not prep
                self.log.info("motion: print on the plate (layer %s), learning the scene", self.layer)
            else:
                self.motion.last = motion.MotionResult(state="waiting")
        if self.printer.motion != "off" and self.motion_open:
            was = self.motion.last.state
            mres = await asyncio.to_thread(self.motion.update, snap.jpeg, snap.taken, size,
                                           self.printer.motion_sensitivity, self.pos)
            if mres.note:
                self.log.info("motion: %s", mres.note)
            if mres.state == "candidate" and was != "candidate":
                self.log.info("motion: possible move (area %.3f)", mres.area)
                self.event("motion", "Something changed on the bed; checking it stays")
        if self.printer.detect != "off" and started:
            await self.check_faults(snap)
        else:
            self.fault_boxes, self.fault_streak = [], {}
        if self.ignored:
            return
        for label, n in self.fault_streak.items():
            if n >= faults.ALERT_STREAK and label not in self.fault_alerted:
                self.fault_alerted.add(label)
                conf = max(b["conf"] for b in self.fault_boxes if b["label"] == label)
                name = training.LABELS.get(label, label)
                await self.alert(snap, "fault", f"Possible problem: {name}", 0xE8A33D, text=(
                    f"{self.filename or 'print'} at {self.progress * 100:.0f}%. The problem-type "
                    f"detector (trial) saw {name.lower()} on {n} checks in a row, now {conf * 100:.0f}%. "
                    "It only alerts; it never pauses a print."))
        if mres is not None and mres.state == "moved" and not self.moved:
            self.moved = True
            self.log.warning("part detached (area %.3f)", mres.area)
            before = self.motion.before_jpeg
            if self.printer.motion == "pause" and not self.paused_by_us:
                self.paused_by_us = True
                await self.pause(snap, "moved", "Print paused: a part detached (moved, tipped over or came off the bed)",
                                 before)
            else:
                await self.alert(snap, "moved", "A part detached (moved, tipped over or came off the bed)", 0xD83C3E,
                                 before)
            return
        if self.printer.detect == "off" or not started:
            return
        failing = self.pred.failing(sens, ESCALATING_FACTOR)
        warning = self.pred.failing(sens)
        if failing and self.printer.detect == "pause" and not self.paused_by_us:
            self.paused_by_us = self.failed = self.warned = True
            await self.pause(snap)
        elif failing and not self.failed:
            self.failed = self.warned = True
            await self.alert(snap, "failure", "Print is likely failing", 0xD83C3E)
        elif warning and not self.warned:
            self.warned = True
            await self.alert(snap, "warning", "Possible print failure", 0xE8A33D)

    async def check_faults(self, snap: Snapshot) -> None:
        if self.faults is None or not self.faults.available:
            self.fault_boxes = []
            return
        try:
            boxes, self.fault_seconds = await self.faults.detect(snap.jpeg)
        except Exception as e:
            self.log.warning("problem-type model: %s", e)
            self.fault_boxes = []
            return
        self.fault_boxes = boxes
        hot = {b["label"] for b in boxes if b["conf"] >= faults.ALERT_CONF}
        self.fault_streak = {k: self.fault_streak.get(k, 0) + 1 for k in hot}
        for k, n in self.fault_streak.items():
            if n == 1:
                self.log.info("problem type %s above %.0f%%", k, faults.ALERT_CONF * 100)

    async def check_printer_ai(self, exc) -> None:
        """The printer's own AI detection paused the print (U1 defect_detection): keep the
        frame as a flagged frame, marked as reported by the printer, so it waits on the
        AI Training page like our own alerts, and notify. The printer clears the exception
        when the print resumes or a new one starts, so each report is handled once."""
        if not isinstance(exc, dict) or exc.get("id") != PRINTER_AI_ID:
            self.printer_ai_seen = None
            return
        key = (exc.get("code"), exc.get("message"), exc.get("index"))
        if key == self.printer_ai_seen:
            return
        self.printer_ai_seen = key
        code = exc.get("code")
        name, label = PRINTER_AI_CODES.get(code, (str(exc.get("message") or "problem"), "other"))
        title = f"Printer's own AI detection paused the print: {name}"
        self.log.warning("%s (exception %s code %s)", title.lower(), PRINTER_AI_ID, code)
        snap = await self.save_printer_ai(title, name, label, {
            "id": PRINTER_AI_ID, "code": code, "message": exc.get("message", "")})
        await self.tell_printer_ai(title, f"{self.filename or 'print'} at "
                                   f"{self.progress * 100:.0f}%. Check the printer, then resume "
                                   "or cancel the print.", snap, pausing=True)

    async def printer_ai_report(self, reason: str, pausing: bool) -> None:
        """The plugin's report from a Sovol M1D or Zmod's Spaghetti detector: it is sure."""
        if reason.startswith("seg_failed"):
            name, label = "view not recognized", "other"
            why = ("The printer's AI could not find what it looks for in the picture several "
                   "times in a row. That can be spaghetti, or something in front of the camera.")
        else:
            name, label = "spaghetti", "spaghetti"
            m = re.fullmatch(r"classification_(\d+)_of_(\d+)", reason)
            why = "The printer's AI saw spaghetti" + (
                f" in {m[1]} of {m[2]} pictures." if m else ".")
        title = ("Printer's own AI detection paused the print: " if pausing
                 else "Printer's own AI detection: ") + name
        self.log.warning("%s (%s)", title.lower(), reason or "no reason given")
        snap = await self.save_printer_ai(title, name, label, {
            "id": "sovol", "code": reason, "message": why})
        if self.ignored and not pausing:
            return                  # "Not a failure" silences alerts for this print
        text = f"{self.filename or 'print'} at {self.progress * 100:.0f}%. {why}"
        if not pausing:
            text += " The print goes on."
        await self.tell_printer_ai(title, text, snap, pausing)

    async def tell_printer_ai(self, title: str, text: str, snap: Snapshot | None,
                              pausing: bool) -> None:
        color = 0xD83C3E if pausing else 0xE8A33D
        await self.to_screen("printerai", title, text, color, paused=pausing)
        # No console line: it would wait behind the pause, and the printer wrote its own
        await self.notifier.send(self.mr, f"{self.printer.name}: {title}", text, color, snap,
                                 console=False)

    def printer_ai_kind(self) -> str:
        """Whose detection this printer has of its own: "snapmaker" (U1), what the plugin
        says ("sovol", "zmod"), or "" for none we can handle."""
        if self.noodle_on is not None:
            return "snapmaker"
        return str((self.plugin_status or {}).get("printer_ai") or "")

    def printer_ai_mode(self) -> str:
        """A U1 always pauses when it sees something, so its noodle detection is either
        that or off; the others follow our setting."""
        if self.noodle_on is not None:
            return "pause" if self.noodle_on else "off"
        return self.printer.printer_ai

    async def set_noodle(self, on: bool) -> None:
        """Turn the U1's noodle detection on or off, as its touchscreen does. The main
        switch only ever goes on, and only when noodle detection needs it. The other
        detections (dirty bed, residue, nozzle) keep their own settings."""
        params = {"noodle_enable:int": int(on)}      # :int = Moonraker sends a number
        if on and not self.noodle_main:
            params["main_enable:int"] = 1
        await self.mr.post("/printer/defect_detection/config", **params)
        self.noodle_on, self.noodle_main = on, self.noodle_main or on

    async def save_printer_ai(self, title: str, name: str, label: str, ai: dict) -> Snapshot | None:
        """Keep the frame of a report by the printer's own AI; None = no picture."""
        snap = self.snap
        if snap is None or time.time() - snap.taken > PRINTER_AI_FRAME_AGE:
            try:
                snap = await self.fetch_snapshot()
            except (MoonrakerError, aiohttp.ClientError, asyncio.TimeoutError, OSError) as e:
                self.log.warning("printer AI reported %s, but no snapshot: %s", name, e)
                self.event("printerai", f"{title} (no snapshot)")
                return None
        if not snap.size[0]:
            snap.size = training._jpeg_size(snap.jpeg)
        folder = self.cfg.detection.flagged_dir / self.printer.name
        path = detect.save_flagged(folder, "printerai", snap)
        self._save_info(path, {
            "kind": "printerai", "reason": f"{title}. {self.filename or 'print'} at {self.progress * 100:.0f}%.",
            "size": list(snap.size), "boxes": [b for b in snap.boxes if b["conf"] >= detect.VISUALIZATION_THRESH],
            "cells": [], "faults": [b for b in self.fault_boxes if b["conf"] >= faults.SHOW_CONF],
            "reported_by": "printer_ai",
            "printer_ai": {**ai, "name": name, "label": label},
            "file": self.filename, "progress": round(self.progress, 3)})
        self.event("printerai", title)
        return snap

    def save(self, kind: str, snap: Snapshot, before: bytes | None, reason: str = "") -> Path:
        """Keep the frame, and next to it (same name, .json) what was detected and why:
        the boxes to draw on it later and the alert's wording. Returns the frame's path."""
        folder = self.cfg.detection.flagged_dir / self.printer.name
        cells = self.motion.last.cells if kind == "moved" else []
        if before is not None:
            path = detect.save_flagged(folder, "before", Snapshot(jpeg=before, taken=snap.taken))
            self._save_info(path, {"kind": "before", "reason": "A few minutes before: " + reason,
                                   "size": list(snap.size), "boxes": [], "cells": cells, "faults": []})
        path = detect.save_flagged(folder, kind, snap)
        self._save_info(path, {
            "kind": kind, "reason": reason, "size": list(snap.size),
            "boxes": [b for b in snap.boxes if b["conf"] >= detect.VISUALIZATION_THRESH],
            "cells": cells,
            "faults": [b for b in self.fault_boxes if b["conf"] >= faults.SHOW_CONF],
            "score": round(self.pred.normalized(self.printer.sensitivity), 3),
            "file": self.filename, "progress": round(self.progress, 3)})
        return path

    def _save_info(self, jpg: Path, info: dict) -> None:
        try:
            jpg.with_suffix(".json").write_text(json.dumps({"t": time.time(), **info}), encoding="utf-8")
        except OSError as e:
            self.log.warning("could not save the detection info: %s", e)

    async def alert(self, snap: Snapshot, kind: str, title: str, color: int,
                    before: bytes | None = None, text: str = "") -> None:
        self.log.warning("%s (score %.2f)", title.lower(), self.pred.normalized(
            self.printer.sensitivity))
        self.save(kind, snap, before, f"{title}. {text or self.describe(kind)}")
        self.event(kind, title)
        body = text or self.describe(kind)
        shown = await self.to_screen(kind, title, body, color, paused=False)
        await self.notifier.send(self.mr, f"{self.printer.name}: {title}",
                                 body, color, snap, before, console=not shown)

    async def pause(self, snap: Snapshot, kind: str = "paused",
                    title: str = "Print paused: likely failure",
                    before: bytes | None = None) -> None:
        frame = self.save(kind, snap, before, f"{title}. {self.describe(kind)}")
        paused = False
        try:
            await self.mr.post("/printer/print/pause")
            paused = True
            self.log.warning("paused the print (%s)", title.lower())
            # The web page pops up a window for it: which frame, and which
            # detector paused ("detect" = spaghetti, "motion" = part detached)
            self.event("paused", title, file=frame.name,
                       detector="motion" if kind == "moved" else "detect")
        except (MoonrakerError, aiohttp.ClientError, asyncio.TimeoutError) as e:
            title = f"{title.split(': ', 1)[-1]}; pause FAILED ({e})"
            self.log.error("pause failed: %s", e)
            self.event("failure", f"Pause failed: {e}")
        shown = await self.to_screen(kind, title, self.describe(kind), 0xD83C3E, paused=paused)
        await self.notifier.send(self.mr, f"{self.printer.name}: {title}",
                                 self.describe(kind), 0xD83C3E, snap, before, console=not shown)

    async def to_screen(self, kind: str, title: str, text: str, color: int,
                        paused: bool) -> bool:
        """Hand the alert to the printer screen (the PrintWarden HelixScreen plugin
        holds printwarden-klipper's screen lease) instead of a console error line:
        the screen shows one PrintWarden dialog that each new alert replaces, where
        console errors would each pop up on their own. False = no screen, or it
        could not be reached: the console line goes out as before."""
        if not (self.plugin_status or {}).get("screen"):
            return False
        try:
            await self.mr.post("/printer/printwarden/alert", title=title, text=text, kind=kind,
                               severity="error" if color == 0xD83C3E else "warning",
                               paused="1" if paused else "0")
            return True
        except (MoonrakerError, aiohttp.ClientError, asyncio.TimeoutError) as e:
            self.log.warning("alert to the printer screen failed: %s", e)
            return False

    def describe(self, kind: str = "") -> str:
        where = f"{self.filename or 'print'} at {self.progress * 100:.0f}%"
        if kind == "moved":
            return (f"{where}. The picture changed on the bed and stayed changed; "
                    "compare with the earlier snapshot.")
        return (f"{where}, failure score "
                f"{self.pred.normalized(self.printer.sensitivity) * 100:.0f}%")

    # --- page actions ---

    def ignore(self) -> None:
        self.ignored = True
        self.event("ignored", "Marked as not a failure; no more alerts this print")
        self.motion.reset(keep_frames=True)

    async def clear_screen(self) -> None:
        """Take the alert off the printer screen once it is dealt with here. A paused
        print keeps it: the screen still offers Resume, and the alert ends by itself
        when the print runs again."""
        if self.state == "paused" or not (self.plugin_status or {}).get("screen"):
            return
        try:
            await self.mr.post("/printer/printwarden/alert", clear="all")
        except (MoonrakerError, aiohttp.ClientError, asyncio.TimeoutError) as e:
            self.log.warning("clearing the alert on the printer screen failed: %s", e)

    def unignore(self) -> None:
        if not self.ignored:
            return
        self.ignored = False
        self.event("unignored", "Not a failure undone; alerts are on again")

    def status(self) -> dict:
        p = self.printer
        sens = p.sensitivity
        score = self.pred.normalized(sens) if self.pred.current_frame_num else 0.0
        level = "ok"
        spaghetti = p.detect != "off"
        if self.state == "printing" and (spaghetti or p.motion != "off"):
            if (spaghetti and self.pred.failing(sens, ESCALATING_FACTOR)) or self.moved:
                level = "failing"
            elif spaghetti and self.pred.failing(sens):
                level = "warning"
            elif spaghetti and self.pred.current_frame_num < detect.INIT_SAFE_FRAME_NUM:
                level = "warming"
        # score_level: the spaghetti model alone; level also counts the trial problem-type alerts
        score_level = level
        if level in ("ok", "warming") and self.fault_alerted and not self.ignored                 and self.state == "printing" and p.detect != "off":
            level = "warning"
        return {
            "name": p.name, "host": p.host, "mode": p.mode, "detect": p.detect,
            "motion_mode": p.motion, "bed": p.bed, "printer_ai": self.printer_ai_mode(),
            "printer_ai_kind": self.printer_ai_kind(),
            "timelapse_on": p.timelapse_on,
            "stream": stream_url(p, pick_webcam(self.cams, p.webcam)),
            "online": self.online, "error": self.error or self.model.error,
            "state": self.state, "filename": self.filename, "progress": self.progress,
            "score": round(score, 3), "level": level, "score_level": score_level,
            "print_started": self.print_started,
            "plugin": self.plugin_info(),
            "ignored": self.ignored,
            "extruding": self.extruding(),
            "frames": self.pred.current_frame_num,
            "safe_frames": detect.INIT_SAFE_FRAME_NUM,
            "snapshot": None if self.snap is None else {
                "t": self.snap.taken, "size": self.snap.size, "boxes": [] if not spaghetti else [
                    b for b in self.snap.boxes if b["conf"] >= detect.VISUALIZATION_THRESH]},
            "history": list(self.history),
            "events": list(self.events),
            "infer_ms": round(self.infer_seconds * 1000),
            "motion": None if p.motion == "off" else {
                "state": "moved" if self.moved else self.motion.last.state,
                "score": round(min(self.motion.last.score, 9.99), 2),
                "cells": self.motion.last.cells if self.motion.last.score >= 0.5 else []},
            "faults": None if self.faults is None or not self.faults.available else {
                "boxes": [b for b in self.fault_boxes if b["conf"] >= faults.SHOW_CONF],
                "streak": self.fault_streak, "alerted": sorted(self.fault_alerted),
                "alert_conf": faults.ALERT_CONF, "alert_streak": faults.ALERT_STREAK,
                "ms": round(self.fault_seconds * 1000), "error": self.faults.error},
        }

    async def maybe_pair(self, state: str) -> None:
        """Pair the printer plugin with this server while the printer is idle: when it
        isn't paired, has another name for the printer, or is paired with a server
        that doesn't answer (this one moved). A plugin paired with another
        PrintWarden that answers is left alone."""
        st, url = self.plugin_status, server_url(self.cfg)
        if not st or not url or state in ACTIVE:
            return
        server = (st.get("server") or "").rstrip("/")
        if server == url and st.get("printer_name") == self.printer.name:
            return
        if st.get("paired") and server != url and st.get("server_ok") is not False:
            return
        if time.monotonic() - self.pair_tried < PAIR_RETRY:
            return
        self.pair_tried = time.monotonic()
        script = f'PRINTWARDEN_PAIR SERVER={url} NAME="{self.printer.name}"'
        try:
            await self.mr.post("/printer/gcode/script", script=script)
        except (MoonrakerError, aiohttp.ClientError, asyncio.TimeoutError) as e:
            self.log.warning("pairing the printer plugin failed: %s", e)
            return
        self.log.info("paired the printer plugin with %s", url)
        self.event("plugin", "Paired the printer plugin with this PrintWarden")

    async def sync_printer_ai(self, state: str) -> None:
        """Give the plugin this printer's printer_ai setting when it has another one. It
        keeps a copy, so the detection works on when this server is away. Not during a
        start macro: the command would wait behind it."""
        st = self.plugin_status
        if not st or not st.get("printer_ai") or (state in ACTIVE and not self.extruding()):
            return
        want = self.printer.printer_ai
        if (st.get("settings") or {}).get("printer_ai") == want:
            return
        if (st.get("server") or "").rstrip("/") != server_url(self.cfg):
            return                  # another PrintWarden's, or not paired yet
        if time.monotonic() - self.ai_sync_tried < PRINTER_AI_SYNC_RETRY:
            return
        self.ai_sync_tried = time.monotonic()
        try:
            await self.mr.post("/printer/gcode/script",
                               script=f"PRINTWARDEN_SET PRINTER_AI={want}")
        except (MoonrakerError, aiohttp.ClientError, asyncio.TimeoutError) as e:
            self.log.warning("sending the printer AI setting to the plugin failed: %s", e)
            return
        self.log.info("printer AI setting on the printer is now %s", want)

    def plugin_info(self) -> dict | None:
        """The printer plugin for the page: None = not installed (or printer offline
        and it never said hello)."""
        st, hi = self.plugin_status, self.plugin_hello
        if st is None and hi is None:
            return None
        out = {"version": (st or hi or {}).get("version", ""),
               "platform": (st or hi or {}).get("platform", ""),
               "settings": (st or hi or {}).get("settings") or {}}
        if st is not None:
            url = server_url(self.cfg)
            out.update(paired=bool(st.get("paired")), server=st.get("server", ""),
                       other_server=bool(st.get("paired") and url
                                         and (st.get("server") or "").rstrip("/") != url),
                       server_ok=st.get("server_ok"), last_error=st.get("last_error", ""),
                       gate=st.get("gate", ""), gate_message=st.get("gate_message", ""))
        if hi is not None:
            out["hello"] = hi["t"]
        if self.gate_last is not None:
            out["gate_last"] = self.gate_last
        store = BedStore(self.cfg.detection.flagged_dir.parent / "bedcheck" / self.printer.name)
        out["bed_refs"] = len(store.refs())
        out["bed_area"] = store.area()
        return out

    def flagged(self, this_print: bool = False) -> list[Path]:
        """Flagged frames, newest first; with this_print, only those since the current
        (or last) print started, when that is known."""
        folder = self.cfg.detection.flagged_dir / self.printer.name
        files = sorted(folder.glob("*.jpg"), reverse=True) if folder.exists() else []
        if this_print and self.print_started:
            since = datetime.fromtimestamp(self.print_started).strftime("%Y%m%d_%H%M%S")
            files = [f for f in files if f.name[:15] >= since]
        return files

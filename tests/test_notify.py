"""Telegram and email alerts: settings checks, secrets kept from the page, the
messages themselves, and the Notifier sending to every channel at once."""

import asyncio
import email
import json
import types

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from printwarden import config, notify, web as pwweb
from printwarden.monitor import Notifier

TOKEN = "123456789:AAH" + "x" * 32
JPEG = b"\xff\xd8\xff\xe0fakejpeg"


def make_cfg(tmp_path):
    return config.Config(printers=[], output_dir=tmp_path, state_file=tmp_path / "state.json",
                         settings_file=tmp_path / "data" / "settings.json")


def apply(cfg, loading=False, **notify_opts):
    config.apply_settings(cfg, {"notify": notify_opts}, loading=loading)


MAIL = dict(email_to="me@example.com", smtp_host="smtp.example.com", smtp_user="me@example.com",
            smtp_password="secret")


# --- settings ----------------------------------------------------------------

def test_telegram_settings_checked(tmp_path):
    cfg = make_cfg(tmp_path)
    with pytest.raises(ValueError, match="bot token"):
        apply(cfg, telegram_token="not-a-token")
    with pytest.raises(ValueError, match="chat"):
        apply(cfg, telegram_chat="hello world")
    apply(cfg, telegram_token=f"  {TOKEN} ", telegram_chat="-1001234567890")
    assert cfg.notify.telegram_token == TOKEN
    apply(cfg, telegram_chat="@my_printers")
    assert cfg.notify.telegram_chat == "@my_printers"


def test_email_settings_checked(tmp_path):
    cfg = make_cfg(tmp_path)
    with pytest.raises(ValueError, match="not an email address"):
        apply(cfg, **{**MAIL, "email_to": "me@example.com, nobody"})
    with pytest.raises(ValueError, match="mail server"):
        apply(cfg, email_to="me@example.com")
    with pytest.raises(ValueError, match="sender"):
        apply(cfg, **{**MAIL, "smtp_user": "me"})
    with pytest.raises(ValueError, match="security"):
        apply(cfg, **{**MAIL, "smtp_security": "tls1.0"})
    with pytest.raises(ValueError, match="port"):
        apply(cfg, **{**MAIL, "smtp_port": 70000})
    with pytest.raises(ValueError, match="sender"):
        apply(cfg, **{**MAIL, "email_from": "x@example.com\r\nBcc: y@example.com"})
    apply(cfg, **{**MAIL, "email_to": "me@example.com;you@example.org  other@example.net",
                  "smtp_user": "me", "email_from": "PrintWarden <pw@example.com>",
                  "smtp_security": "SSL", "smtp_port": "465"})
    assert cfg.notify.email_to == "me@example.com, you@example.org, other@example.net"
    assert cfg.notify.smtp_security == "ssl" and cfg.notify.smtp_port == 465


def test_mail_password_only_for_its_server(tmp_path):
    cfg = make_cfg(tmp_path)
    apply(cfg, **MAIL)
    # The page sends every field on save, unchanged ones too: the password stays
    apply(cfg, **{k: v for k, v in MAIL.items() if k != "smtp_password"}, smtp_port=587,
          smtp_security="starttls")
    assert cfg.notify.smtp_password == "secret"
    # Another server without the password typed again: removed
    apply(cfg, smtp_host="evil.example.net")
    assert cfg.notify.smtp_password == ""
    apply(cfg, smtp_password="secret")
    apply(cfg, smtp_user="other@example.com", smtp_password="new")
    assert cfg.notify.smtp_password == "new"
    apply(cfg, smtp_security="none")
    assert cfg.notify.smtp_password == ""
    # Loading the settings file never removes it
    apply(cfg, smtp_password="secret")
    apply(cfg, loading=True, smtp_host="smtp2.example.com")
    assert cfg.notify.smtp_password == "secret"


def test_secrets_never_go_to_the_page(tmp_path):
    cfg = make_cfg(tmp_path)
    config.save_settings(cfg, {"notify": {**MAIL, "telegram_token": TOKEN,
                                          "telegram_chat": "42",
                                          "discord_webhook": "https://discord.com/api/webhooks/1/x"}})
    data = pwweb.public_settings(cfg)["notify"]
    for k in config.SECRETS:
        assert k not in data and data[k + "_set"] is True
    assert data["telegram_chat"] == "42" and data["email_to"] == "me@example.com"
    blob = json.dumps(data)
    assert TOKEN not in blob and "secret" not in blob
    # Left out of a save: kept. Empty: removed. Both survive a reload of the file.
    config.save_settings(cfg, {"notify": {"telegram_chat": "43"}})
    assert cfg.notify.telegram_token == TOKEN
    config.save_settings(cfg, {"notify": {"telegram_token": ""}})
    fresh = make_cfg(tmp_path)
    config.apply_settings(fresh, config.read_settings(cfg.settings_file), loading=True)
    assert fresh.notify.telegram_token == "" and fresh.notify.smtp_password == "secret"


# --- Telegram ----------------------------------------------------------------

def run_telegram(monkeypatch, handler, fn):
    """Runs fn(session) against a fake api.telegram.org served by handler."""
    async def go():
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", handler)
        async with TestServer(app) as server:
            monkeypatch.setattr(notify, "TELEGRAM_API", str(server.make_url("")).rstrip("/"))
            async with aiohttp.ClientSession() as session:
                return await fn(session)
    return asyncio.run(go())


async def read_form(request):
    """Multipart with pictures, a plain form without (Telegram takes both)."""
    form = {}
    for name, value in (await request.post()).items():
        if isinstance(value, web.FileField):
            form[name] = (value.file.read(), value.filename)
        else:
            form[name] = (value.encode(), None)
    return form


def test_telegram_photo_message_and_album(monkeypatch):
    seen = []

    async def handler(request):
        seen.append((request.path, await read_form(request)))
        return web.json_response({"ok": True, "result": {}})

    async def fn(session):
        one = await notify.send_telegram(session, TOKEN, "42", "AD5X: Print paused <!>",
                                         "spaghetti & more", [("snapshot", JPEG, "")])
        two = await notify.send_telegram(session, TOKEN, "42", "AD5X: Part moved", "look",
                                         [("snapshot", JPEG, ""), ("before", JPEG, "Earlier")])
        none = await notify.send_telegram(session, TOKEN, "42", "Low on space", "x" * 5000, [])
        return one, two, none

    assert run_telegram(monkeypatch, handler, fn) == ("", "", "")
    (p1, f1), (p2, f2), (p3, f3) = seen
    assert p1 == f"/bot{TOKEN}/sendPhoto"
    assert f1["chat_id"][0] == b"42" and f1["parse_mode"][0] == b"HTML"
    assert f1["caption"][0].decode() == "<b>AD5X: Print paused &lt;!&gt;</b>\nspaghetti &amp; more"
    assert f1["photo"] == (JPEG, "snapshot.jpg")
    assert p2.endswith("/sendMediaGroup")
    media = json.loads(f2["media"][0])
    assert [m["media"] for m in media] == ["attach://snapshot", "attach://before"]
    assert media[0]["caption"].startswith("<b>AD5X: Part moved</b>") and media[1]["caption"] == "Earlier"
    assert f2["snapshot"][0] == JPEG and f2["before"][0] == JPEG
    assert p3.endswith("/sendMessage")
    text = f3["text"][0].decode()
    assert text.endswith("…") and len(text) <= notify.TEXT_MAX + len("<b></b>")


def test_telegram_errors_are_readable_and_hide_the_token(monkeypatch):
    async def handler(request):
        await request.read()
        if "sendPhoto" in request.path:
            return web.json_response({"ok": False, "error_code": 401,
                                      "description": "Unauthorized"}, status=401)
        return web.json_response({"ok": False, "error_code": 400,
                                  "description": "Bad Request: chat not found"}, status=400)

    async def fn(session):
        return (await notify.send_telegram(session, TOKEN, "42", "t", "x", [("s", JPEG, "")]),
                await notify.send_telegram(session, TOKEN, "42", "t", "x", []))

    unauthorized, no_chat = run_telegram(monkeypatch, handler, fn)
    assert "token" in unauthorized and TOKEN not in unauthorized
    assert no_chat.startswith("chat not found")

    async def refused():
        monkeypatch.setattr(notify, "TELEGRAM_API", "http://127.0.0.1:9")
        async with aiohttp.ClientSession() as session:
            return await notify.send_telegram(session, TOKEN, "42", "t", "x", [])
    err = asyncio.run(refused())
    assert err and TOKEN not in err


def test_telegram_chats(monkeypatch):
    updates = {"ok": True, "result": [
        {"update_id": 1, "message": {"text": "hi", "chat": {"id": 42, "type": "private",
                                                            "first_name": "Dave", "last_name": "P"}}},
        {"update_id": 2, "message": {"text": "again", "chat": {"id": 42, "type": "private",
                                                               "first_name": "Dave"}}},
        {"update_id": 3, "channel_post": {"chat": {"id": -1001, "type": "channel",
                                                   "title": "Printers"}}},
        {"update_id": 4, "my_chat_member": {"chat": {"id": -5, "type": "group",
                                                     "title": "Workshop"}}},
    ]}
    status = {"code": 200}

    async def handler(request):
        assert request.path == f"/bot{TOKEN}/getUpdates"
        assert "offset" not in request.query     # reading must not mark them as read
        if status["code"] != 200:
            return web.json_response({"ok": False, "description": "Conflict"}, status=status["code"])
        return web.json_response(updates)

    chats = run_telegram(monkeypatch, handler, lambda s: notify.telegram_chats(s, TOKEN))
    assert chats == [{"id": "42", "name": "Dave", "type": "private"},
                     {"id": "-1001", "name": "Printers", "type": "channel"},
                     {"id": "-5", "name": "Workshop", "type": "group"}]
    # No text from the messages goes back to the page
    assert "hi" not in json.dumps(chats)
    status["code"] = 409
    with pytest.raises(ValueError, match="webhook"):
        run_telegram(monkeypatch, handler, lambda s: notify.telegram_chats(s, TOKEN))


# --- email -------------------------------------------------------------------

def test_email_with_pictures_inline():
    msg = notify.build_email("PrintWarden <pw@example.com>", ["a@example.com", "b@example.com"],
                             "C5: Print paused", "Spaghetti at 40%.\nPaused.",
                             [("snapshot", JPEG, ""), ("before", JPEG, "A few minutes earlier")])
    parsed = email.message_from_bytes(msg.as_bytes())
    assert parsed["Subject"] == "C5: Print paused" and parsed["To"] == "a@example.com, b@example.com"
    assert parsed["Message-ID"].endswith("@example.com>")
    assert parsed.get_content_type() == "multipart/alternative"
    plain, related = parsed.get_payload()
    assert "Spaghetti at 40%." in plain.get_payload(decode=True).decode()
    assert related.get_content_type() == "multipart/related"
    html_part, *pics = related.get_payload()
    body = html_part.get_payload(decode=True).decode()
    assert "Spaghetti at 40%.<br>Paused." in body and "A few minutes earlier" in body
    assert len(pics) == 2
    for pic in pics:
        assert pic.get_content_type() == "image/jpeg" and pic.get_payload(decode=True) == JPEG
        assert f'cid:{pic["Content-ID"][1:-1]}' in body
        assert pic.get_content_disposition() == "inline"
    text_only = notify.build_email("pw@example.com", ["a@example.com"], "Low on space", "2 GB", [])
    assert text_only.get_content_type() == "text/plain"


class FakeSMTP:
    log: list = []

    def __init__(self, host, port, timeout=None, context=None):
        self.log.append(("connect", type(self).__name__, host, port))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.log.append(("quit",))

    def starttls(self, context=None):
        self.log.append(("starttls",))

    def login(self, user, password):
        self.log.append(("login", user, password))

    def send_message(self, msg):
        self.log.append(("send", msg["To"]))


class FakeSMTP_SSL(FakeSMTP):
    pass


def test_send_email_security_modes(monkeypatch):
    monkeypatch.setattr(notify.smtplib, "SMTP", FakeSMTP)
    monkeypatch.setattr(notify.smtplib, "SMTP_SSL", FakeSMTP_SSL)
    msg = notify.build_email("pw@example.com", ["a@example.com"], "t", "x", [])
    FakeSMTP.log.clear()
    notify.send_email("smtp.example.com", 587, "starttls", "u", "p", msg)
    assert FakeSMTP.log == [("connect", "FakeSMTP", "smtp.example.com", 587), ("starttls",),
                            ("login", "u", "p"), ("send", "a@example.com"), ("quit",)]
    FakeSMTP.log.clear()
    notify.send_email("smtp.example.com", 465, "ssl", "u", "p", msg)
    assert FakeSMTP.log[0] == ("connect", "FakeSMTP_SSL", "smtp.example.com", 465)
    assert ("starttls",) not in FakeSMTP.log
    FakeSMTP.log.clear()
    notify.send_email("relay.lan", 25, "none", "", "", msg)
    assert [e[0] for e in FakeSMTP.log] == ["connect", "send", "quit"]


def test_email_errors_in_words():
    import smtplib
    assert "user name or password" in notify.email_error(
        smtplib.SMTPAuthenticationError(535, b"5.7.8 Username and Password not accepted"))
    assert notify.email_error(smtplib.SMTPRecipientsRefused({})).startswith("SMTPRecipientsRefused")
    assert notify.email_error(ConnectionRefusedError(61, "Connection refused")).startswith(
        "ConnectionRefusedError")


# --- the Notifier ------------------------------------------------------------

def test_notifier_sends_everywhere_at_once(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path)
    notifier = Notifier(cfg, session=None)
    assert notifier.channels() == []
    apply(cfg, telegram_token=TOKEN)
    assert notifier.channels() == []             # no chat yet
    apply(cfg, telegram_chat="42", **MAIL)
    assert notifier.channels() == ["telegram", "email"]
    sent = []

    async def fake_telegram(session, token, chat, title, text, images):
        sent.append(("telegram", chat, title, [n for n, *_ in images]))
        await asyncio.sleep(0.2)
        return ""

    def fake_send_email(host, port, security, user, password, msg):
        sent.append(("email", host, msg["Subject"], msg["To"]))
        raise ConnectionRefusedError(61, "Connection refused")

    monkeypatch.setattr(notify, "send_telegram", fake_telegram)
    monkeypatch.setattr(notify, "send_email", fake_send_email)
    snap = types.SimpleNamespace(jpeg=JPEG)

    async def go():
        loop = asyncio.get_running_loop()
        started = loop.time()
        res = await notifier.send(None, "V400: Part moved", "Look.", 0xE8A33D, snap, JPEG)
        return res, loop.time() - started

    results, took = asyncio.run(go())
    assert results["telegram"] == "" and results["email"].startswith("ConnectionRefusedError")
    assert ("telegram", "42", "V400: Part moved", ["snapshot", "before"]) in sent
    assert ("email", "smtp.example.com", "V400: Part moved", "me@example.com") in sent
    assert took < 0.4


def test_test_alert_endpoint(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path)
    notifier = Notifier(cfg, session=None)
    sup = types.SimpleNamespace(cfg=cfg, notifier=notifier, detectors={}, session=None)

    async def fake_telegram(*args):
        return "chat not found: send the bot a message first"
    monkeypatch.setattr(notify, "send_telegram", fake_telegram)

    async def go():
        app = web.Application()
        app["sup"] = sup
        app.router.add_post("/api/test-notify", pwweb.test_notify)
        app.router.add_post("/api/telegram/chats", pwweb.telegram_chats)
        async with TestClient(TestServer(app)) as c:
            first = await c.post("/api/test-notify")
            out = [(first.status, await first.json())]
            apply(cfg, telegram_token=TOKEN, telegram_chat="42")
            second = await c.post("/api/test-notify")     # no printers: no snapshot, no console
            out.append((second.status, await second.json()))
            cross = await c.post("/api/telegram/chats", json={},
                                 headers={"Sec-Fetch-Site": "cross-site"})
            out.append((cross.status, None))
            bad = await c.post("/api/telegram/chats", json={"token": "nope"})
            out.append((bad.status, await bad.json()))
            return out

    (s1, d1), (s2, d2), (s3, _), (s4, d4) = asyncio.run(go())
    assert s1 == 400 and "Telegram" in d1["error"]
    assert s2 == 200 and d2 == {"ok": False, "results": {"telegram": "chat not found: send the bot a message first"}}
    assert s3 == 403
    assert s4 == 400 and "bot token" in d4["error"]

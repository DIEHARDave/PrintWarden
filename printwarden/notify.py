"""Alert channels besides Discord: Telegram (through a bot) and email (SMTP).

Both carry the same alert as the Discord embed: the title, the text and the
flagged snapshot, plus the earlier picture when a part came loose."""

import asyncio
import html
import json
import re
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr

import aiohttp

TELEGRAM_API = "https://api.telegram.org"
TOKEN_RE = re.compile(r"^\d{5,}:[A-Za-z0-9_-]{30,}$")
# A chat id (negative for groups and channels) or a public channel's @name
CHAT_RE = re.compile(r"^(-?\d{1,20}|@[A-Za-z][A-Za-z0-9_]{4,31})$")
ADDR_RE = re.compile(r"^[^@\s,;<>\"']+@[^@\s,;<>\"']+\.[^@\s,;<>\"']+$")
HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?$")
SECURITY = ("starttls", "ssl", "none")
MAX_RECIPIENTS = 10
CAPTION_MAX = 1024           # Telegram counts the text as shown, after the HTML
TEXT_MAX = 4096


def addresses(text: str) -> list[str]:
    """The alert recipients: addresses separated by commas, semicolons or spaces."""
    return [a for a in re.split(r"[,;\s]+", text or "") if a]


def sender_address(text: str) -> str:
    """The address in "x@y" or "Name <x@y>", or "" when it isn't one."""
    if "\r" in text or "\n" in text:
        return ""
    addr = parseaddr(text)[1]
    return addr if ADDR_RE.match(addr) else ""


# --- Telegram ----------------------------------------------------------------

def _caption(title: str, text: str, limit: int) -> str:
    room = max(0, limit - len(title) - 1)
    if len(text) > room:
        text = text[:max(0, room - 1)] + "…"
    return f"<b>{html.escape(title)}</b>\n{html.escape(text)}"


def _telegram_error(status: int, body: str) -> str:
    try:
        desc = json.loads(body).get("description") or ""
    except (ValueError, AttributeError):
        desc = ""
    if status == 401:
        return "Telegram doesn't know this bot token"
    if desc.startswith("Bad Request: chat not found"):
        return "chat not found: send the bot a message first (or add it to the group)"
    if status == 403:
        return desc or "the bot may not write to this chat"
    return f"HTTP {status} {desc or body[:200]}".strip()


async def send_telegram(session: aiohttp.ClientSession, token: str, chat: str,
                        title: str, text: str, images: list[tuple[str, bytes, str]]) -> str:
    """Posts the alert to a Telegram chat. images: (name, JPEG, caption) in order.
    Returns "" when sent, else what went wrong (never with the token in it)."""
    form = aiohttp.FormData()
    form.add_field("chat_id", chat)
    if not images:
        method = "sendMessage"
        form.add_field("text", _caption(title, text, TEXT_MAX))
        form.add_field("parse_mode", "HTML")
    elif len(images) == 1:
        method = "sendPhoto"
        form.add_field("caption", _caption(title, text, CAPTION_MAX))
        form.add_field("parse_mode", "HTML")
        name, jpeg, _ = images[0]
        form.add_field("photo", jpeg, filename=f"{name}.jpg", content_type="image/jpeg")
    else:
        method = "sendMediaGroup"
        media = []
        for i, (name, jpeg, caption) in enumerate(images[:10]):
            item = {"type": "photo", "media": f"attach://{name}"}
            if i == 0:
                item.update(caption=_caption(title, text, CAPTION_MAX), parse_mode="HTML")
            elif caption:
                item["caption"] = caption[:CAPTION_MAX]
            media.append(item)
            form.add_field(name, jpeg, filename=f"{name}.jpg", content_type="image/jpeg")
        form.add_field("media", json.dumps(media))
    try:
        async with session.post(f"{TELEGRAM_API}/bot{token}/{method}", data=form,
                                timeout=aiohttp.ClientTimeout(total=30)) as resp:
            if resp.status < 300:
                return ""
            return _telegram_error(resp.status, await resp.text())
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        return (f"{type(e).__name__}: {e}" if str(e) else type(e).__name__).replace(token, "…")


async def telegram_chats(session: aiohttp.ClientSession, token: str) -> list[dict]:
    """The chats the bot got messages from lately (Telegram keeps them 24 hours), so
    the page can offer them instead of asking for a chat id. Reading them does not
    mark them as read. Raises ValueError with a reason the page can show."""
    try:
        async with session.get(f"{TELEGRAM_API}/bot{token}/getUpdates",
                               params={"timeout": "0", "limit": "100"},
                               timeout=aiohttp.ClientTimeout(total=20)) as resp:
            body = await resp.text()
            status = resp.status
    except (aiohttp.ClientError, asyncio.TimeoutError) as e:
        raise ValueError(f"couldn't reach Telegram ({type(e).__name__})") from None
    if status == 409:
        raise ValueError("this bot has a webhook set, so its messages can't be read here: "
                         "type the chat id instead")
    if status >= 300:
        raise ValueError(_telegram_error(status, body))
    chats: dict[str, dict] = {}
    for update in json.loads(body).get("result") or []:
        for key in ("message", "edited_message", "channel_post", "my_chat_member"):
            chat = (update.get(key) or {}).get("chat")
            if not chat or "id" not in chat:
                continue
            name = chat.get("title") or " ".join(
                x for x in (chat.get("first_name"), chat.get("last_name")) if x) \
                or (f"@{chat['username']}" if chat.get("username") else "")
            chats[str(chat["id"])] = {"id": str(chat["id"]), "name": name,
                                      "type": chat.get("type") or ""}
    return list(chats.values())


# --- email -------------------------------------------------------------------

def build_email(sender: str, to: list[str], title: str, text: str,
                images: list[tuple[str, bytes, str]]) -> EmailMessage:
    """A plain-text alert with an HTML version that shows the pictures inline."""
    msg = EmailMessage()
    msg["Subject"] = title
    msg["From"] = sender
    msg["To"] = ", ".join(to)
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=sender_address(sender).rsplit("@", 1)[-1] or None)
    msg.set_content(f"{text}\n\n-- \nPrintWarden\n")
    if images:
        cids = [make_msgid() for _ in images]
        pics = "".join(
            (f"<p>{html.escape(caption)}</p>" if caption else "")
            + f'<p><img src="cid:{cid[1:-1]}" alt="{html.escape(name)}" style="max-width:100%"></p>'
            for (name, _, caption), cid in zip(images, cids))
        body = html.escape(text).replace("\n", "<br>")
        msg.add_alternative(f"<html><body><p><b>{html.escape(title)}</b></p><p>{body}</p>{pics}"
                            "<p style=\"color:#888\">PrintWarden</p></body></html>", subtype="html")
        part = msg.get_payload()[1]
        for (name, jpeg, _), cid in zip(images, cids):
            part.add_related(jpeg, "image", "jpeg", cid=cid, filename=f"{name}.jpg",
                             disposition="inline")
    return msg


def send_email(host: str, port: int, security: str, user: str, password: str,
               msg: EmailMessage) -> None:
    """Blocking: run it in a thread. Raises on failure (smtplib/OSError/ssl errors)."""
    ctx = ssl.create_default_context()
    if security == "ssl":
        smtp = smtplib.SMTP_SSL(host, port, timeout=30, context=ctx)
    else:
        smtp = smtplib.SMTP(host, port, timeout=30)
    with smtp:
        if security == "starttls":
            smtp.starttls(context=ctx)
        if user and password:
            smtp.login(user, password)
        smtp.send_message(msg)


def email_error(e: Exception) -> str:
    if isinstance(e, smtplib.SMTPAuthenticationError):
        return "the mail server refused the user name or password"
    if isinstance(e, smtplib.SMTPNotSupportedError):
        return f"the mail server doesn't support that ({e}); try another security setting"
    if isinstance(e, smtplib.SMTPResponseException):
        reply = e.smtp_error.decode("utf-8", "replace") if isinstance(e.smtp_error, bytes) \
            else str(e.smtp_error)
        return f"mail server said {e.smtp_code} {reply}"[:300]
    if isinstance(e, ssl.SSLError):
        return f"TLS failed ({e.reason or e}); check the port and security setting"
    return (f"{type(e).__name__}: {e}" if str(e) else type(e).__name__)[:300]

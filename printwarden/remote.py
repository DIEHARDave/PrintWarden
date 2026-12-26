"""Remote access over Tailscale: which addresses PrintWarden's Tailscale hands to
your own devices, and what its state is.

PrintWarden never controls Tailscale. It writes the addresses to reach, one per
line, to <remote dir>/want/routes; remote-agent.sh (root, in the Tailscale
container or as the printwarden-remote service) checks and applies them. The
state is read from tailscaled's socket, which gives everyone but root reading only.

PRINTWARDEN_REMOTE_DIR        the folder shared with the agent; not set = remote access not installed
PRINTWARDEN_TAILSCALE_SOCKET  tailscaled's socket (default <remote dir>/run/tailscaled.sock)"""

import asyncio
import ipaddress
import json
import logging
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web

from . import __version__, config, storage

log = logging.getLogger("remote")
MODES = ("printers", "network")
CGNAT = ipaddress.ip_network("100.64.0.0/10")      # Tailscale's own addresses
MIN_PREFIX = 16
MAX_HOSTS = 128
NAME_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9._-]{0,251}[A-Za-z0-9])?$")
# The only other site that may ask whether a PrintWarden is here (/api/hello)
ONLINE = "https://projects.die-hard.net"


def remote_dir() -> Path | None:
    d = os.environ.get("PRINTWARDEN_REMOTE_DIR", "").strip()
    return Path(d) if d else None


def socket_path() -> str:
    s = os.environ.get("PRINTWARDEN_TAILSCALE_SOCKET", "").strip()
    d = remote_dir()
    return s or (str(d / "run" / "tailscaled.sock") if d else "")


def is_tailscale_host(name: str) -> bool:
    """An address only devices on the tailnet can use (printers can't)."""
    name = name.lower().rstrip(".")
    if name.endswith(".ts.net"):
        return True
    try:
        return ipaddress.ip_address(name) in CGNAT
    except ValueError:
        return False


def _settings_file(cfg) -> Path:
    return Path(cfg.settings_file).with_name("remote.json")


def load(cfg) -> dict:
    try:
        raw = json.loads(_settings_file(cfg).read_text(encoding="utf-8"))
        return check(raw)
    except (OSError, ValueError, TypeError):
        return {"mode": "printers", "networks": [], "page_hosts": [], "extra_hosts": [], "removed_hosts": []}


def _hosts(value) -> list[str]:
    if not isinstance(value, list) or len(value) > MAX_HOSTS:
        raise ValueError(f"send a list of at most {MAX_HOSTS} addresses")
    out = []
    for h in value:
        h = str(h).strip()
        if not h:
            continue
        if not NAME_RE.match(h):
            raise ValueError(f"not an address: {h[:60]}")
        if h not in out:
            out.append(h)
    return out


def check(data) -> dict:
    """Settings from the page (or the file), checked. ValueError says what is wrong."""
    if not isinstance(data, dict):
        raise ValueError("send an object")
    mode = data.get("mode", "printers")
    if mode not in MODES:
        raise ValueError("mode must be printers or network")
    nets = []
    raw = data.get("networks") or []
    if not isinstance(raw, list) or len(raw) > 8:
        raise ValueError("send at most 8 networks")
    for n in raw:
        try:
            net = ipaddress.ip_network(str(n).strip(), strict=False)
        except ValueError:
            raise ValueError(f"not a network: {str(n)[:60]} (write it like 192.168.1.0/24)") from None
        if net.version != 4 or net.prefixlen < MIN_PREFIX or not _private(net.network_address):
            raise ValueError(f"{net}: use a home network such as 192.168.1.0/24 (/{MIN_PREFIX} or smaller)")
        if str(net) not in nets:
            nets.append(str(net))
    if mode == "network" and not nets:
        raise ValueError("enter your network, for example 192.168.1.0/24")
    return {"mode": mode, "networks": nets, "page_hosts": _hosts(data.get("page_hosts") or []),
            "extra_hosts": _hosts(data.get("extra_hosts") or []),
            "removed_hosts": _hosts(data.get("removed_hosts") or [])}


def fixed_hosts(cfg) -> list[str]:
    """Always reachable: PrintWarden itself and the printers it knows."""
    own = urlsplit(config.server_url(cfg)).hostname or ""
    return [h for h in dict.fromkeys([own, *(p.host for p in cfg.printers)]) if h]


def merged(cfg, saved: dict, data) -> dict:
    """What a page sends, on top of what is saved. Each browser knows only its
    own printers, so its page_hosts are added, never the whole list. An address
    leaves with remove_hosts, and stays away although a browser may still send
    it, until restore_hosts or "Other addresses" brings it back."""
    new = check({**data, "removed_hosts": []} if isinstance(data, dict) else data)
    drop, back = _hosts(data.get("remove_hosts") or []), _hosts(data.get("restore_hosts") or [])
    allowed = {*back, *new["extra_hosts"]}
    removed = [h for h in dict.fromkeys([*saved["removed_hosts"], *drop]) if h not in allowed]
    skip = {*removed, *fixed_hosts(cfg)}
    new["page_hosts"] = _hosts([h for h in dict.fromkeys([*saved["page_hosts"], *new["page_hosts"], *back]) if h not in skip])
    new["removed_hosts"] = removed[-MAX_HOSTS:]
    return new


def _private(ip) -> bool:
    return (ip.version == 4 and ip.is_private
            and not (ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast))


def wanted(cfg, s: dict | None = None) -> tuple[list[str], list[str]]:
    """(routes, left out): the addresses to reach from away, and the hosts that
    can't be one: names (a phone away from home can't look them up) and
    addresses that aren't on a home network."""
    s = s or load(cfg)
    if s["mode"] == "network":
        return sorted(s["networks"]), []
    routes, left = set(), []
    for h in [*fixed_hosts(cfg), *s["page_hosts"], *s["extra_hosts"]]:
        try:
            ip = ipaddress.ip_address(h)
        except ValueError:
            if h and h != "localhost" and h not in left:
                left.append(h)
            continue
        if _private(ip):
            routes.add(ip)
        elif not ip.is_loopback and h not in left:
            left.append(h)
    return [f"{ip}/32" for ip in sorted(routes)], left


def sync(cfg) -> str:
    """Hand the wanted addresses to the agent. Returns what went wrong, or ""."""
    d = remote_dir()
    if d is None:
        return ""
    want = d / "want"
    if not want.is_dir():
        return "the Tailscale part isn't running yet"
    routes, _ = wanted(cfg)
    text = "".join(r + "\n" for r in routes)
    f = want / "routes"
    try:
        if f.exists() and f.read_text(encoding="utf-8") == text:
            return ""
        tmp = want / "routes.tmp"
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(f)
        log.info("remote access: %s", ", ".join(routes) or "no addresses")
    except OSError as e:
        log.warning("could not write %s: %s", f, e)
        return f"could not write {f}: {e.strerror or e}"
    return ""


async def tailscale_status() -> dict | None:
    """tailscaled's own status, or None when it doesn't answer."""
    path = socket_path()
    if not path or not hasattr(aiohttp, "UnixConnector") or not os.path.exists(path):
        return None
    try:
        async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(path=path),
                                         timeout=aiohttp.ClientTimeout(total=4)) as s:
            # tailscaled refuses any other Host
            async with s.get("http://local-tailscaled.sock/localapi/v0/status?peers=false") as r:
                if r.status != 200:
                    return None
                d = await r.json(content_type=None)
                return d if isinstance(d, dict) else None
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError, RuntimeError):
        return None


def covered(route: str, approved: list[str]) -> bool:
    net = ipaddress.ip_network(route)
    for a in approved:
        try:
            other = ipaddress.ip_network(a, strict=False)
        except ValueError:
            continue
        if other.version == net.version and net.subnet_of(other):
            return True
    return False


async def info(sup) -> dict:
    cfg = sup.cfg
    s = load(cfg)
    routes, left = wanted(cfg, s)
    out = {**s, "fixed_hosts": fixed_hosts(cfg), "installed": remote_dir() is not None, "docker": storage.in_docker(),
           "address": config.server_url(cfg), "routes": routes, "left_out": left,
           "state": "", "error": ""}
    if not out["installed"]:
        return out
    out["error"] = await asyncio.to_thread(sync, cfg)
    try:
        said = (remote_dir() / "run" / "error").read_text(encoding="utf-8", errors="replace").strip()
        out["error"] = out["error"] or said[:400]
    except OSError:
        pass
    st = await tailscale_status()
    if st is None:
        return out
    me = st.get("Self") or {}
    url = str(st.get("AuthURL") or "")
    approved = [*(me.get("AllowedIPs") or []), *(me.get("PrimaryRoutes") or [])]
    out.update(state=str(st.get("BackendState") or ""),
               login_url=url if re.match(r"^https?://", url) else "",
               name=str(me.get("DNSName") or me.get("HostName") or "").rstrip("."),
               ips=[str(i) for i in me.get("TailscaleIPs") or []],
               key_expiry=str(me.get("KeyExpiry") or ""),
               waiting=[r for r in routes if not covered(r, approved)])
    return out


async def get_remote(request: web.Request) -> web.Response:
    return web.json_response(await info(request.app["sup"]), headers={"Cache-Control": "no-store"})


async def put_remote(request: web.Request) -> web.Response:
    storage._guard(request)
    sup = request.app["sup"]
    try:
        data = await request.json()
        s = merged(sup.cfg, load(sup.cfg), data)      # no await from here on: two browsers can't overwrite each other
        f = _settings_file(sup.cfg)
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(s, indent=2), encoding="utf-8")
        tmp.replace(f)
    except (ValueError, TypeError) as e:
        return web.json_response({"error": str(e)}, status=400)
    except OSError as e:
        return web.json_response({"error": f"could not save: {e}"}, status=500)
    return web.json_response(await info(sup))


async def hello(request: web.Request) -> web.Response:
    """Is a PrintWarden here? Pegboard Online asks, to offer this server's full
    Pegboard. Says only that and the version: no printers, no settings."""
    headers = {"Cache-Control": "no-store", "Vary": "Origin"}
    if request.headers.get("Origin") == ONLINE:
        headers["Access-Control-Allow-Origin"] = ONLINE
        if request.headers.get("Access-Control-Request-Private-Network"):
            headers["Access-Control-Allow-Private-Network"] = "true"
    if request.method == "OPTIONS":
        return web.Response(status=204, headers=headers)
    return web.json_response({"product": "PrintWarden", "version": __version__}, headers=headers)


def routes() -> list:
    return [web.get("/api/remote", get_remote), web.put("/api/remote", put_remote),
            web.get("/api/hello", hello), web.options("/api/hello", hello)]

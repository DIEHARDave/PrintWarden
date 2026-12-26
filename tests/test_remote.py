"""Remote access: which addresses are handed to Tailscale, its state, and the
/api/hello Pegboard Online looks for."""

import asyncio
import json
import sys
import tempfile
import types

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from printwarden import config, remote


@pytest.fixture
def sup(tmp_path, monkeypatch):
    monkeypatch.delenv("PRINTWARDEN_URL", raising=False)
    monkeypatch.setenv("PRINTWARDEN_REMOTE_DIR", str(tmp_path / "remote"))
    monkeypatch.delenv("PRINTWARDEN_TAILSCALE_SOCKET", raising=False)
    (tmp_path / "remote" / "want").mkdir(parents=True)
    (tmp_path / "remote" / "run").mkdir()
    cfg = config.Config(printers=[types.SimpleNamespace(host="192.168.1.50"), types.SimpleNamespace(host="t1.local")],
                        output_dir=tmp_path, state_file=tmp_path / "state.json",
                        settings_file=tmp_path / "data" / "settings.json")
    cfg.web.url = "http://192.168.1.20:8095"
    return types.SimpleNamespace(cfg=cfg)


def call(sup, fn):
    async def go():
        app = web.Application()
        app["sup"] = sup
        app.add_routes(remote.routes())
        async with TestClient(TestServer(app)) as c:
            return await fn(c)
    return asyncio.run(go())


def test_only_printwarden_and_the_printers_by_default(sup):
    routes, left = remote.wanted(sup.cfg)
    assert routes == ["192.168.1.20/32", "192.168.1.50/32"]
    assert left == ["t1.local"]


def test_public_loopback_and_tailscale_addresses_are_never_routes(sup):
    s = remote.check({"extra_hosts": ["8.8.8.8", "127.0.0.1", "169.254.1.1", "100.101.1.2", "0.0.0.0", "10.0.0.9"]})
    routes, left = remote.wanted(sup.cfg, s)
    assert routes == ["10.0.0.9/32", "192.168.1.20/32", "192.168.1.50/32"]
    assert "8.8.8.8" in left and "100.101.1.2" in left


@pytest.mark.parametrize("bad", ["0.0.0.0/0", "8.8.8.0/24", "10.0.0.0/8", "::/0", "x", "127.0.0.0/16"])
def test_bad_networks_are_refused(bad):
    with pytest.raises(ValueError):
        remote.check({"mode": "network", "networks": [bad]})


def test_network_mode():
    assert remote.check({"mode": "network", "networks": ["192.168.1.7/24"]})["networks"] == ["192.168.1.0/24"]
    with pytest.raises(ValueError):
        remote.check({"mode": "network"})


@pytest.mark.parametrize("bad", ["a b", "x\n0.0.0.0/0", "../etc", "-x"])
def test_bad_hosts_are_refused(bad):
    with pytest.raises(ValueError):
        remote.check({"extra_hosts": [bad]})


def test_tailscale_hosts():
    assert remote.is_tailscale_host("pw.tail1.ts.net") and remote.is_tailscale_host("100.100.1.1")
    assert not remote.is_tailscale_host("192.168.1.20") and not remote.is_tailscale_host("100.1.1.1")


def test_put_saves_and_hands_over_the_routes(sup, tmp_path):
    async def go(c):
        r = await c.put("/api/remote", json={"mode": "printers", "page_hosts": ["192.168.1.60"]})
        assert r.status == 200
        assert (await c.put("/api/remote", json={"mode": "all"})).status == 400
        r = await c.put("/api/remote", json={}, headers={"Sec-Fetch-Site": "cross-site"})
        assert r.status == 403
        r = await c.put("/api/remote", data="{}", headers={"Content-Type": "text/plain"})
        assert r.status == 415
        return await (await c.get("/api/remote")).json()
    d = call(sup, go)
    assert (tmp_path / "remote/want/routes").read_text().split() == ["192.168.1.20/32", "192.168.1.50/32", "192.168.1.60/32"]
    assert d["page_hosts"] == ["192.168.1.60"] and d["installed"] and d["state"] == ""


def test_browsers_add_addresses_and_removed_ones_stay_out(sup):
    async def go(c):
        async def put(**kw):
            r = await c.put("/api/remote", json=kw)
            assert r.status == 200
            return await r.json()
        await put(page_hosts=["192.168.1.60"])
        d = await put(page_hosts=["192.168.1.61", "192.168.1.50"])           # another browser
        assert d["page_hosts"] == ["192.168.1.60", "192.168.1.61"]           # .50 is the server's own printer
        assert d["fixed_hosts"] == ["192.168.1.20", "192.168.1.50", "t1.local"]
        d = await put(remove_hosts=["192.168.1.60"])
        assert "192.168.1.60/32" not in d["routes"] and d["removed_hosts"] == ["192.168.1.60"]
        d = await put(page_hosts=["192.168.1.60"], removed_hosts=[])         # the first browser again
        assert d["page_hosts"] == ["192.168.1.61"] and d["removed_hosts"] == ["192.168.1.60"]
        d = await put(restore_hosts=["192.168.1.60"])
        assert "192.168.1.60/32" in d["routes"] and d["removed_hosts"] == []
        await put(remove_hosts=["192.168.1.60"])
        d = await put(extra_hosts=["192.168.1.60"])                          # typed in: wanted after all
        assert "192.168.1.60/32" in d["routes"] and d["removed_hosts"] == []
        d = await put(remove_hosts=["192.168.1.50"])                         # a monitored printer always stays
        assert "192.168.1.50/32" in d["routes"]
        assert (await c.put("/api/remote", json={"remove_hosts": ["a b"]})).status == 400
        assert (await c.put("/api/remote", json=[])).status == 400
    call(sup, go)


def test_settings_from_before_removing_existed(sup):
    f = remote._settings_file(sup.cfg)
    f.parent.mkdir(parents=True)
    f.write_text('{"mode": "printers", "networks": [], "page_hosts": ["192.168.1.60"], "extra_hosts": []}')
    assert remote.load(sup.cfg)["page_hosts"] == ["192.168.1.60"] and remote.load(sup.cfg)["removed_hosts"] == []


def test_not_installed(sup, monkeypatch):
    monkeypatch.delenv("PRINTWARDEN_REMOTE_DIR")
    d = call(sup, lambda c: _json(c, "/api/remote"))
    assert d["installed"] is False


async def _json(c, path):
    return await (await c.get(path)).json()


@pytest.mark.skipif(sys.platform == "win32", reason="unix socket")
def test_state_from_tailscaled(sup, monkeypatch):
    async def status(request):
        assert request.host == "local-tailscaled.sock"
        return web.json_response({"BackendState": "Running", "AuthURL": "javascript:alert(1)", "Self": {
            "DNSName": "printwarden.tail1.ts.net.", "TailscaleIPs": ["100.64.0.1"],
            "AllowedIPs": ["100.64.0.1/32", "192.168.1.20/32"]}})

    async def go(c):
        app = web.Application()
        app.router.add_get("/localapi/v0/status", status)
        runner = web.AppRunner(app)
        await runner.setup()
        with tempfile.TemporaryDirectory() as d:       # short: socket paths are limited
            await web.UnixSite(runner, f"{d}/s").start()
            monkeypatch.setenv("PRINTWARDEN_TAILSCALE_SOCKET", f"{d}/s")
            try:
                return await _json(c, "/api/remote")
            finally:
                await runner.cleanup()
    d = call(sup, go)
    assert d["state"] == "Running" and d["name"] == "printwarden.tail1.ts.net"
    assert d["waiting"] == ["192.168.1.50/32"] and d["login_url"] == ""


def test_hello_is_readable_by_pegboard_online_only(sup):
    async def go(c):
        ok = await c.get("/api/hello", headers={"Origin": remote.ONLINE})
        other = await c.get("/api/hello", headers={"Origin": "https://example.com"})
        pre = await c.options("/api/hello", headers={"Origin": remote.ONLINE, "Access-Control-Request-Private-Network": "true"})
        return await ok.json(), dict(ok.headers), dict(other.headers), pre.status, dict(pre.headers)
    body, h, other, pre, ph = call(sup, go)
    assert set(body) == {"product", "version"} and body["product"] == "PrintWarden"
    assert h["Access-Control-Allow-Origin"] == remote.ONLINE
    assert "Access-Control-Allow-Origin" not in other
    assert pre == 204 and ph["Access-Control-Allow-Private-Network"] == "true"

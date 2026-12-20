"""Storage: the timelapse folder setting, the Files page API, overwrite oldest
and the low-space alert."""

import asyncio
import os
import time
import types
from pathlib import Path

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from printwarden import config, storage

GB = storage.GB


def make_cfg(tmp_path, **storage_opts):
    out = tmp_path / "output"
    out.mkdir(exist_ok=True)
    cfg = config.Config(printers=[], output_dir=out, state_file=tmp_path / "data" / "state.json",
                        settings_file=tmp_path / "data" / "settings.json")
    cfg.output_base = out
    for k, v in storage_opts.items():
        setattr(cfg.storage, k, v)
    return cfg


def put(path: Path, size: int = 10, age_days: float = 0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    t = time.time() - age_days * 86400
    os.utime(path, (t, t))
    return path


# --- the folder setting -------------------------------------------------------

def test_output_dir_must_stay_inside_the_allowed_folders(tmp_path):
    cfg = make_cfg(tmp_path)
    assert config.check_output_dir(cfg, str(cfg.output_dir / "videos")) == cfg.output_dir / "videos"
    assert config.check_output_dir(cfg, "") == cfg.output_dir
    for bad in ("/etc", "relative/path", str(cfg.output_dir / ".." / "elsewhere"), str(tmp_path)):
        with pytest.raises(ValueError):
            config.check_output_dir(cfg, bad)
    # A link inside the folder that points out of it doesn't count as inside
    (cfg.output_dir / "out").symlink_to(tmp_path)
    with pytest.raises(ValueError):
        config.check_output_dir(cfg, str(cfg.output_dir / "out" / "x"))
    # Folders listed under storage: roots: are allowed too
    other = tmp_path / "nas"
    cfg.storage.roots = [str(other)]
    assert config.check_output_dir(cfg, str(other / "tl")) == other / "tl"


def test_page_settings_round_trip_and_checks(tmp_path):
    cfg = make_cfg(tmp_path)
    data = config.settings_dict(cfg)
    assert data["timelapse"] == {"output_dir": str(cfg.output_dir), "render_cancelled": False}
    data["timelapse"] = {"output_dir": str(cfg.output_dir / "tl"), "render_cancelled": True}
    data["storage"].update(low_space_gb=20, overwrite_oldest=True, max_gb=100, keep_newest=3)
    data["ffmpeg"] = {"crf": 28, "preset": "slow"}
    config.save_settings(cfg, data)
    assert cfg.output_dir == cfg.output_base / "tl" and cfg.render_cancelled
    assert (cfg.storage.low_space_gb, cfg.storage.overwrite_oldest, cfg.storage.max_gb,
            cfg.storage.keep_newest) == (20, True, 100, 3)
    assert (cfg.ffmpeg.crf, cfg.ffmpeg.preset) == (28, "slow")
    for section, bad in (("ffmpeg", {"crf": 60}), ("ffmpeg", {"preset": "turbo"}),
                         ("storage", {"low_space_gb": -1}), ("timelapse", {"output_dir": "/etc"})):
        with pytest.raises(ValueError):
            config.apply_settings(cfg, {**config.settings_dict(cfg), section: bad})


def test_a_stale_saved_folder_does_not_stop_startup(tmp_path):
    cfg = make_cfg(tmp_path)
    config.apply_settings(cfg, {"timelapse": {"output_dir": "/somewhere/else"}}, loading=True)
    assert cfg.output_dir == cfg.output_base


# --- where the folder lives -----------------------------------------------------

MOUNTINFO = """\
600 500 0:50 / / rw,relatime - overlay overlay rw,lowerdir=/x
601 600 8:1 /var/lib/docker/volumes/pw_data/_data /data rw,relatime - ext4 /dev/sda1 rw
602 600 8:1 /var/lib/docker/volumes/pw_output/_data /output rw,relatime - ext4 /dev/sda1 rw
603 600 0:60 / /mnt/nas rw,relatime - cifs //nas/share rw
604 600 0:61 /c/Timelapses /timelapses rw - 9p drvfs rw
"""


def test_where_tells_container_volume_and_mounted_apart():
    assert storage.where(Path("/work/x"), MOUNTINFO)["kind"] == "container"
    assert storage.where(Path("/output/AD5X"), MOUNTINFO)["kind"] == "volume"
    nas = storage.where(Path("/mnt/nas/tl"), MOUNTINFO)
    assert nas["kind"] == "mounted" and nas["fstype"] == "cifs"
    assert storage.where(Path("/timelapses"), MOUNTINFO)["kind"] == "mounted"


# --- listing and deleting ---------------------------------------------------------

def test_scan_lists_videos_with_their_pictures(tmp_path):
    out = tmp_path / "out"
    put(out / "AD5X" / "a.mp4", 100, 2)
    put(out / "AD5X" / "a.jpg", 5)
    put(out / "AD5X" / "b.mp4.part", 50)
    put(out / "U1" / "c.mp4", 200, 1)
    put(out / "U1" / "c_cover.jpg", 7)
    put(out / "U1" / "notes.txt", 3)
    folders = {f["name"]: f for f in storage.scan(out)}
    ad5x = folders["AD5X"]["files"]
    assert [f["name"] for f in ad5x] == ["a.mp4"]
    assert ad5x[0]["preview"] == "a.jpg" and ad5x[0]["size"] == 105
    u1 = {f["name"]: f for f in folders["U1"]["files"]}
    assert set(u1) == {"c.mp4", "notes.txt"}
    assert u1["c.mp4"]["preview"] == "c_cover.jpg" and u1["notes.txt"]["kind"] == "other"


def test_file_names_cannot_leave_the_folder(tmp_path):
    out = tmp_path / "out"
    put(tmp_path / "secret.txt")
    (out / "P").mkdir(parents=True)
    (out / "P" / "link.mp4").symlink_to(tmp_path / "secret.txt")
    for folder, name in ((("..", "secret.txt")), ("P", "../../secret.txt"), ("P", "link.mp4"),
                         ("P", ".hidden"), ("", "x"), ("P", "a/b")):
        with pytest.raises(web.HTTPBadRequest):
            storage.file_path(out, folder, name)


def test_remove_takes_the_picture_and_remembers(tmp_path):
    out = tmp_path / "out"
    put(out / "U1" / "c.mp4", 200)
    put(out / "U1" / "c_cover.jpg", 7)
    removed = storage.Removed(tmp_path / "removed.json")
    assert storage.remove(out, "U1", "c.mp4", removed) == 207
    assert not any((out / "U1").iterdir())
    again = storage.Removed(tmp_path / "removed.json")
    assert ("U1", "c.mp4") in again and ("U1", "c_cover.jpg") in again


# --- overwrite oldest -----------------------------------------------------------------

def vid(name, size, mtime):
    return {"name": name, "size": size, "mtime": mtime, "kind": "video"}


def test_prune_plan_deletes_oldest_first_and_keeps_the_newest():
    folders = [{"name": "A", "files": [vid("a1", 10, 1), vid("a2", 10, 5), vid("a3", 10, 9)]},
               {"name": "B", "files": [vid("b1", 10, 2), vid("b2", 10, 8),
                                        {"name": "x.txt", "size": 99, "mtime": 0, "kind": "other"}]}]
    # 25 short of the free-space level: the three oldest videos, never the newest per printer
    plan = storage.prune_plan(folders, free=75, low=100, cap=0, keep_newest=1)
    assert [(f, v["name"]) for f, v in plan] == [("A", "a1"), ("B", "b1"), ("A", "a2")]
    # Nothing to do when space is fine
    assert storage.prune_plan(folders, free=500, low=100, cap=0, keep_newest=1) == []
    # Size cap: 50 of videos down to 30
    plan = storage.prune_plan(folders, free=500, low=100, cap=30, keep_newest=0)
    assert [v["name"] for _, v in plan] == ["a1", "b1"]
    # Even when space can't be found, the newest stay
    plan = storage.prune_plan(folders, free=0, low=10 ** 6, cap=0, keep_newest=2)
    assert [v["name"] for _, v in plan] == ["a1"]
    # The video just saved is never deleted
    plan = storage.prune_plan(folders, free=0, low=10 ** 6, cap=0, keep_newest=0, keep={("A", "a1")})
    assert ("A", "a1") not in [(f, v["name"]) for f, v in plan]


class FakeNotifier:
    def __init__(self):
        self.sent = []

    async def send(self, mr, title, text, color, snap, before=None, console=True):
        assert mr is None and not console
        self.sent.append(title)


def test_low_space_alerts_once_and_overwrite_deletes(tmp_path, monkeypatch):
    cfg = make_cfg(tmp_path, low_space_gb=1)
    put(cfg.output_dir / "A" / "old.mp4", 100, 3)
    put(cfg.output_dir / "A" / "new.mp4", 100, 1)
    free = {"v": int(0.5 * GB)}

    def fake_disk(path):
        return {"total": 10 * GB, "used": 10 * GB - free["v"], "free": free["v"]}
    monkeypatch.setattr(storage, "disk", fake_disk)
    n = FakeNotifier()
    st = storage.Storage(cfg, n)

    async def run():
        await st.check()
        await st.check()
        assert n.sent == ["Low on space for timelapses"] and st.last["low"]
        free["v"] = 2 * GB                      # space back: the alert re-arms
        await st.check()
        assert not st.last["low"]
        free["v"] = int(0.5 * GB)
        cfg.storage.overwrite_oldest, cfg.storage.keep_newest = True, 1
        await st.check()
    asyncio.run(run())
    assert not (cfg.output_dir / "A" / "old.mp4").exists()
    assert (cfg.output_dir / "A" / "new.mp4").exists()
    assert n.sent[1:] == ["Old timelapses deleted", "Low on space for timelapses"]
    assert ("A", "old.mp4") in st.removed


# --- the web API -------------------------------------------------------------------

async def client_for(cfg):
    sup = types.SimpleNamespace(cfg=cfg, storage=storage.Storage(cfg, FakeNotifier()))
    app = web.Application()
    app["sup"] = sup
    app.add_routes(storage.routes())
    return TestClient(TestServer(app)), sup


def test_files_api_lists_serves_and_deletes(tmp_path):
    cfg = make_cfg(tmp_path)
    put(cfg.output_dir / "A" / "v.mp4", 100)
    put(cfg.output_dir / "A" / "v.jpg", 5)
    put(cfg.output_dir / "A" / "page.html", 5)

    async def run():
        client, sup = await client_for(cfg)
        async with client:
            d = await (await client.get("/api/files")).json()
            assert d["folders"][0]["name"] == "A"
            r = await client.get("/api/files/A/v.mp4")
            assert r.status == 200 and r.headers["Content-Type"] == "video/mp4"
            # Anything that isn't a video or picture downloads, never shows as a page
            r = await client.get("/api/files/A/page.html")
            assert r.headers["Content-Type"] == "application/octet-stream"
            assert "attachment" in r.headers["Content-Disposition"]
            assert (await client.get("/api/files/A/..%2F..%2Fx")).status in (400, 404)
            # Deleting needs JSON from this site
            body = {"files": [{"folder": "A", "name": "v.mp4"}]}
            r = await client.post("/api/files/delete", data='{"files": []}',
                                  headers={"Content-Type": "text/plain"})
            assert r.status == 415
            r = await client.post("/api/files/delete", json=body, headers={"Sec-Fetch-Site": "cross-site"})
            assert r.status == 403
            r = await client.post("/api/files/delete", json=body)
            d = await r.json()
            assert d["deleted"] == 1 and d["freed"] == 105
            assert not (cfg.output_dir / "A" / "v.jpg").exists()
            # Check folder: allowed and writable, or why not
            d = await (await client.post("/api/storage/check-folder",
                                         json={"dir": str(cfg.output_dir / "new")})).json()
            assert d["ok"] and (cfg.output_dir / "new").is_dir()
            d = await (await client.post("/api/storage/check-folder", json={"dir": "/etc"})).json()
            assert not d["ok"]
    asyncio.run(run())

"""AI Training: Discard of a frame copied from a flagged frame clears that flagged
frame too, so it no longer waits for review."""

import types

from printwarden import training


def make_sup(tmp_path):
    flagged = tmp_path / "data" / "flagged"
    cfg = types.SimpleNamespace(detection=types.SimpleNamespace(flagged_dir=flagged),
                                printers=[types.SimpleNamespace(name="U1")])
    return types.SimpleNamespace(cfg=cfg)


def test_discard_clears_flagged(tmp_path):
    sup = make_sup(tmp_path)
    d = sup.cfg.detection.flagged_dir / "U1"
    d.mkdir(parents=True)
    (d / "20261224_101010_a.jpg").write_bytes(b"x")
    (d / "20261224_101010_a.json").write_text("{}")
    (d / "20261224_111111_b.jpg").write_bytes(b"x")
    assert len(training.pending_flagged(sup)) == 2
    training.discard_flagged(sup, {"printer": "U1", "source": "flagged/20261224_101010_a.jpg"})
    assert [x["file"] for x in training.pending_flagged(sup)] == ["20261224_111111_b.jpg"]
    assert not (d / "20261224_101010_a.json").exists()


def test_discard_ignores_bad_names(tmp_path):
    sup = make_sup(tmp_path)
    d = sup.cfg.detection.flagged_dir / "U1"
    d.mkdir(parents=True)
    (d / "keep.jpg").write_bytes(b"x")
    for rec in ({"printer": "U1", "source": "flagged/../keep.jpg"},
                {"printer": "Other", "source": "flagged/keep.jpg"},
                {"printer": "U1", "source": "camera"}):
        training.discard_flagged(sup, rec)
    assert (d / "keep.jpg").exists()

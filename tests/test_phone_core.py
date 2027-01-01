"""LaneTag on an Android phone (Pegboard's LaneTag tab): the page's own tag
decoding, NDEF rebuilding and OpenSpool writing give what LaneTag's Python
code gives. tests/phone_vectors.json was made with lanetag-link's phone.py and
its copy of lanetag-klipper's decoders and tag writer. Needs Node."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

HERE = Path(__file__).parent
PAGE = HERE.parent / "printwarden/web/tools/pegboard/index.html"

RUN = r"""
const v = JSON.parse(require("fs").readFileSync(process.argv[2], "utf8")), bad = [];
const sortd = (x) => Array.isArray(x) ? x.map(sortd) : x && typeof x === "object" ? Object.fromEntries(Object.keys(x).sort().map((k) => [k, sortd(x[k])])) : x;
const same = (what, got, want) => { const a = JSON.stringify(sortd(got)), b = JSON.stringify(sortd(want)); if (a !== b) bad.push(`${what}\n  got  ${a}\n  want ${b}`); };
v.tags.forEach(([recs, want, ndef], i) => {
  const r = recs.map((x) => ({ ...x, data: new Uint8Array(Buffer.from(x.data, "base64")) }));
  const f = LT.decode(r);
  same("tag " + i, f && { f, title: LT.title(f), nozzle: LT.nozzle(f) }, want);
  same("ndef " + i, Buffer.from(LT.ndef(r)).toString("base64"), ndef);
});
v.writes.forEach(([s, room, want], i) => same(`write ${i} (${room})`, LT.openSpoolFor(s, room), want));
v.spools.forEach(([s, title, color, uids], i) => same("spool " + i, [LT.spoolTitle(s), LT.spoolColor(s), LT.spoolUids(s).sort()], [title, color, uids]));
same("uid 15693", LT.uid("b3:9a:12:34:56:08:04:e0"), "E004085634129AB3");
same("uid 14443", LT.uid("04:a1:b2:c3:d4:e5:f6"), "04A1B2C3D4E5F6");
if (bad.length) { console.log(bad.join("\n")); process.exit(1); }
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node")
def test_phone_core_matches_lanetag(tmp_path):
    page = PAGE.read_text(encoding="utf-8")
    core = page.split("// >>> lanetag-core", 1)[1].split("\n", 1)[1].split("// <<< lanetag-core", 1)[0]
    script = tmp_path / "core.js"
    script.write_text(core + RUN, encoding="utf-8")
    vectors = HERE / "phone_vectors.json"
    assert len(json.loads(vectors.read_text(encoding="utf-8"))["tags"]) > 30
    r = subprocess.run(["node", str(script), str(vectors)], capture_output=True, text=True, encoding="utf-8", timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr

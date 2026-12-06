"""Empty-bed check at print start.

Each printer keeps a few pictures of its bed when empty (data/bedcheck/<printer>/
empty/), saved from the page ("Bed is empty now") or when someone starts a held
print with "Bed is clear, start", which means the bed was clear after all. An
optional bed area (one rectangle, 0..1 of the picture) leaves out what moves
(toolhead, gantry, the room behind the printer).

The check compares the camera picture at a print start with each empty-bed
picture, cell by cell, on local contrast rather than brightness: the picture
minus its blurred self, over the local spread. Room light, the chamber light and
camera exposure change brightness over the whole picture; something on the bed
adds edges of its own. A small shift (camera, bed height) is tolerated. Cells
whose contrast differs from every empty-bed picture form groups; a group of
MIN_CLUSTER cells or more inside the bed area means something is on the bed.

Measured on real frames (2026-12-06): three leftover strands on a C5 bed made a
28-cell group; an AD5X bed under very different light, and with the toolhead
moved, made none.
"""

from __future__ import annotations

import io
import json
import time
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
from PIL import Image

from .motion import clusters

WIDTH = 256           # analysis width in px (height follows the camera aspect)
CELL = 8              # px per grid cell
BLUR = 6              # radius of the blur that local contrast is measured against
SHIFT = 2             # px of shift tolerated between the picture and an empty bed
CELL_THRESH = 0.7     # local-contrast difference for a cell to count as changed
MIN_CLUSTER = 3       # changed cells in one group = something on the bed
CAMERA_MOVED = 0.45   # more of the area changed than this = not the same view
REF_KEEP = 24         # empty-bed pictures kept per printer (plates x heights)
Z_MATCH = 3.0         # mm: an empty-bed picture taken at this Z or this close counts
EMPTY_DIR = "empty"
AREA_FILE = "area.json"


@dataclass
class Check:
    result: str                 # clear, not_clear, unsure or no_reference
    message: str = ""
    changed: float = 0.0        # share of the area's cells that changed
    boxes: list = field(default_factory=list)   # [x0, y0, x1, y1], 0..1, one per group
    refs: int = 0               # empty-bed pictures compared with
    ref: str = ""               # the one that matched best


def gray(jpeg: bytes) -> np.ndarray:
    img = Image.open(io.BytesIO(jpeg))
    img.draft("L", (WIDTH * 2, WIDTH * 2))
    img = img.convert("L")
    h = max(CELL, round(img.height * WIDTH / img.width / CELL) * CELL)
    return np.asarray(img.resize((WIDTH, h), Image.BILINEAR), dtype=np.float32)


_K = np.exp(-0.5 * (np.arange(-3 * BLUR, 3 * BLUR + 1) / BLUR) ** 2)
_K = (_K / _K.sum()).astype(np.float32)


def _blur(a: np.ndarray) -> np.ndarray:
    """Gaussian blur (sigma BLUR), edges repeated: rows, then columns."""
    r = len(_K) // 2
    p = np.pad(a, r, mode="edge")
    rows = sum(k * p[:, i:i + a.shape[1]] for i, k in enumerate(_K))
    return sum(k * rows[i:i + a.shape[0], :] for i, k in enumerate(_K)).astype(np.float32)


def contrast(a: np.ndarray) -> np.ndarray:
    """Local contrast: the picture minus its blur, over the local spread."""
    d = a - _blur(a)
    return d / (np.sqrt(_blur(d * d)) + 6.0)


def _cells(a: np.ndarray) -> np.ndarray:
    gh, gw = a.shape[0] // CELL, a.shape[1] // CELL
    return a[:gh * CELL, :gw * CELL].reshape(gh, CELL, gw, CELL).mean(axis=(1, 3))


def cell_diff(now: np.ndarray, ref: np.ndarray) -> np.ndarray:
    """Per cell, the smallest local-contrast difference over small shifts."""
    h, w = now.shape
    pad = np.pad(ref, SHIFT, mode="edge")
    best = None
    for dy in range(-SHIFT, SHIFT + 1):
        for dx in range(-SHIFT, SHIFT + 1):
            d = _cells(np.abs(now - pad[SHIFT + dy:SHIFT + dy + h, SHIFT + dx:SHIFT + dx + w]))
            best = d if best is None else np.minimum(best, d)
    return best


def area_mask(shape: tuple[int, int], area) -> np.ndarray:
    gh, gw = shape
    mask = np.zeros(shape, dtype=bool)
    if not area:
        mask[:] = True
        return mask
    x0, y0, x1, y1 = area
    mask[int(y0 * gh):max(int(y0 * gh) + 1, int(np.ceil(y1 * gh))),
         int(x0 * gw):max(int(x0 * gw) + 1, int(np.ceil(x1 * gw)))] = True
    return mask


def compare(jpeg: bytes, refs: list[tuple[str, bytes]], area=None) -> Check:
    if not refs:
        return Check("no_reference", "The bed check isn't set up yet: no picture of the"
                     " empty bed. Save one on PrintWarden's AI Monitor panel.")
    now = gray(jpeg)
    cnow = contrast(now)
    best = None
    for name, data in refs:
        ref = gray(data)
        if ref.shape != now.shape:
            continue            # another camera or resolution: not comparable
        diff = cell_diff(cnow, contrast(ref))
        mask = area_mask(diff.shape, area)
        changed = (diff > CELL_THRESH) & mask
        groups = clusters(changed)
        share = float(changed.sum()) / max(1, int(mask.sum()))
        key = (sum(len(g) for g in groups), share)
        if best is None or key < best[0]:
            best = (key, name, groups, share, diff.shape)
    if best is None:
        return Check("unsure", "The camera picture doesn't match the empty-bed pictures"
                     " (another camera or size). Save the empty bed again.", refs=len(refs))
    _, name, groups, share, (gh, gw) = best
    boxes = [[float(round(min(x for _, x in g) / gw, 4)), float(round(min(y for y, _ in g) / gh, 4)),
              float(round((max(x for _, x in g) + 1) / gw, 4)), float(round((max(y for y, _ in g) + 1) / gh, 4))]
             for g in groups]
    out = Check("clear", "", round(share, 3), boxes, len(refs), name)
    if share > CAMERA_MOVED:
        out.result = "unsure"
        out.message = ("The camera view doesn't match the empty bed (camera moved, or the bed"
                       " is at another height).")
    elif groups:
        out.result = "not_clear"
        out.message = "Something may be on the bed."
    return out


class BedStore:
    """One printer's empty-bed pictures and bed area."""

    def __init__(self, folder: Path):
        self.folder = folder

    @property
    def empty_dir(self) -> Path:
        return self.folder / EMPTY_DIR

    def refs(self) -> list[str]:
        if not self.empty_dir.is_dir():
            return []
        return sorted(p.name for p in self.empty_dir.glob("*.jpg"))

    def meta(self, name: str) -> dict:
        """What was saved with a picture: plate (name of the build plate), z (bed
        height it was taken at, mm; None = wherever the bed was), source."""
        try:
            d = json.loads((self.empty_dir / name).with_suffix(".json").read_text())
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def refs_meta(self) -> dict:
        return {n: self.meta(n) for n in self.refs()}

    def pick(self, z=None, explicit: bool = False) -> list[str]:
        """The empty-bed pictures a check compares with. explicit: the bed was moved
        to z for this check, so only pictures taken at that height fit. Otherwise
        those taken without a height, plus those taken near z when it is known."""
        out = []
        for n in self.refs():
            rz = self.meta(n).get("z")
            near = rz is not None and z is not None and abs(float(rz) - float(z)) <= Z_MATCH
            if near or (not explicit and rz is None):
                out.append(n)
        return out

    def load_refs(self, names=None) -> list[tuple[str, bytes]]:
        return [(n, (self.empty_dir / n).read_bytes()) for n in (self.refs() if names is None else names)]

    def _drop(self, name: str) -> None:
        (self.empty_dir / name).unlink(missing_ok=True)
        (self.empty_dir / name).with_suffix(".json").unlink(missing_ok=True)

    def add_ref(self, jpeg: bytes, meta: dict | None = None) -> str:
        self.empty_dir.mkdir(parents=True, exist_ok=True)
        now = time.time()
        name = time.strftime("%Y%m%d_%H%M%S", time.localtime(now)) + f"{int(now * 1000) % 1000:03d}_empty.jpg"
        (self.empty_dir / name).write_bytes(jpeg)
        if meta:
            (self.empty_dir / name).with_suffix(".json").write_text(json.dumps(meta))
        for old in self.refs()[:-REF_KEEP]:
            self._drop(old)
        return name

    def forget(self) -> int:
        names = self.refs()
        for n in names:
            self._drop(n)
        return len(names)

    def area(self):
        try:
            area = json.loads((self.folder / AREA_FILE).read_text()).get("area")
        except (OSError, ValueError, AttributeError):
            return None
        return area if valid_area(area) else None

    def set_area(self, area) -> None:
        self.folder.mkdir(parents=True, exist_ok=True)
        path = self.folder / AREA_FILE
        if area is None:
            path.unlink(missing_ok=True)
            return
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"area": [round(float(v), 4) for v in area]}))
        tmp.replace(path)

    def check(self, jpeg: bytes, z=None, explicit: bool = False) -> Check:
        names = self.pick(z, explicit)
        out = compare(jpeg, self.load_refs(names), self.area())
        if out.result == "no_reference" and explicit and z is not None:
            out.message = (f"No empty-bed picture taken at Z={float(z):g} yet: run"
                           f" PRINTWARDEN_BED_EMPTY Z={float(z):g} with the bed clear.")
        elif out.result == "no_reference" and self.refs():
            out.message = ("No empty-bed picture fits this bed height: save one with the bed"
                           " where it is at a print start (PRINTWARDEN_BED_EMPTY, or Bed is"
                           " empty now on PrintWarden's page).")
        return out


def valid_area(area) -> bool:
    if not isinstance(area, (list, tuple)) or len(area) != 4:
        return False
    try:
        x0, y0, x1, y1 = (float(v) for v in area)
    except (TypeError, ValueError):
        return False
    return 0 <= x0 < x1 <= 1 and 0 <= y0 < y1 <= 1 and (x1 - x0) * (y1 - y0) >= 0.01

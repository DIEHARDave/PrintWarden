"""Generate the PrintWarden logo: mark, lockups and favicons, light and dark.

Usage: python make_logo.py Poppins-Bold.ttf OUTPUT_DIR

The mark is a gold shield with a navy inner panel. The printer's gantry runs
across the top with a gold carriage, an eye watches from the panel (amber
iris, hotend nozzle for a pupil) and a green status light sits at the tip.

On dark backgrounds the ink outline and the navy gantry bar vanish, so the
dark variants give the bar a lighter slate fill and a gold edge.

Favicons at 32-48 px use a simplified mark: thicker lines, no sheen, no
inner rim, no eye highlight. 16 px uses the tiny mark: no carriage, nozzle
or status light, a plain dark pupil. favicon.svg switches between the light and
dark mark with prefers-color-scheme.

PrintWarden Lite uses the same drawing as a silver badge, "Warden" in silver
and a blue LITE tag under the wordmark; its files carry "lite" in the name.

The wordmark is Poppins Bold (SIL OFL), converted to outlines.
PNG and ICO output needs resvg-py and Pillow (pip install resvg-py pillow).
"""
import io, sys
from fontTools.ttLib import TTFont
from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.pens.transformPen import TransformPen
from fontTools.pens.boundsPen import BoundsPen

FONT, OUT = sys.argv[1], sys.argv[2]

INK = "#1b2632"
SLATE_D = "#243241"
SLATE = "#3a4e63"
SLATE_L = "#5a7189"
GOLD = "#f2b632"
GOLD_L = "#ffd86e"
GOLD_D = "#c98a12"
GOLD_DD = "#9a6508"
AMBER = "#f5a623"
GREEN = "#3ecf6e"
WHITE = "#ffffff"
LIGHT = "#eef2f6"
BG_DARK = "#0f1720"
# PrintWarden Lite: silver badge, blue tag
SILVER = "#c3cdd8"
SILVER_L = "#eef3f8"
SILVER_D = "#7f8fa2"
SILVER_DD = "#5c6b7d"
BLUE = "#2b6cb8"
METALS = {"gold": (GOLD, GOLD_L, GOLD_DD), "silver": (SILVER, SILVER_L, SILVER_DD)}

# the shield fills x 59..341, y 57..365 (with its outline); square crop round it
MARK_VIEW = (40, 51, 320, 320)

SHIELD = "M80 70H320Q336 70 336 86V190Q336 300 200 360Q64 300 64 190V86Q64 70 80 70Z"
PANEL = "M96 112H304V192Q304 280 200 330Q96 280 96 192Z"


def f(v):
    s = f"{v:.2f}".rstrip("0").rstrip(".")
    return "0" if s == "-0" else s


def nozzle(cx, cy, s, color):
    """hotend: heater block + cone, centred on (cx, cy), size s"""
    bw, bh = 0.9 * s, 0.45 * s
    top = cy - 0.55 * s
    cy0 = top + bh + 0.06 * s
    return (f'<rect x="{f(cx-bw/2)}" y="{f(top)}" width="{f(bw)}" height="{f(bh)}" rx="{f(0.08*s)}" fill="{color}"/>'
            f'<path d="M{f(cx-0.34*s)} {f(cy0)}H{f(cx+0.34*s)}L{f(cx+0.1*s)} {f(cy0+0.46*s)}H{f(cx-0.1*s)}Z" fill="{color}"/>')


def mark(uid, dark=False, small=False, tiny=False, metal="gold"):
    """the shield mark in 400x400 design units; uid keeps clip ids unique.
    tiny (16 px) keeps only shield, panel, gantry, eye and iris.
    metal "silver" is the PrintWarden Lite badge."""
    small = small or tiny
    M, M_L, M_DD = METALS[metal]
    k = 1.8 if tiny else 1.6 if small else 1.0          # line weight for favicon sizes
    o = [f'<g id="printwarden-mark">']
    o.append(f'<path id="shield" d="{SHIELD}" fill="{M}" stroke="{INK}" stroke-width="{f(10*k)}" stroke-linejoin="round"/>')
    if not small:
        # metallic sheen: lighter left half
        o.append(f'<clipPath id="{uid}-sh"><path d="{SHIELD}"/></clipPath>')
        o.append(f'<path id="sheen" d="M64 60H200V370H64Z" fill="{M_L}" opacity="0.55" clip-path="url(#{uid}-sh)"/>')
    o.append(f'<path id="panel" d="{PANEL}" fill="{SLATE}" stroke="{M_DD}" stroke-width="{f(6*k)}" stroke-linejoin="round"/>')
    # gantry bar + carriage
    bar_fill = SLATE_L if dark else SLATE_D
    bar_edge = M if dark else INK
    o.append(f'<rect id="gantry" x="64" y="70" width="272" height="34" rx="12" fill="{bar_fill}" stroke="{bar_edge}" stroke-width="{f(10*k if not dark else 7*k)}"/>')
    if not tiny:
        o.append(f'<rect id="carriage" x="176" y="62" width="48" height="50" rx="8" fill="{M}" stroke="{INK}" stroke-width="{f(8*k)}"/>')
    # eye
    ex, ey, ew, eh, r = 200, 200, 96, 56, 42
    if small:
        ew, eh, r = 104, 62, 46
    if tiny:
        ew, eh, r = 124, 76, 56
    eye = f"M{ex-ew} {ey}Q{ex} {ey-2*eh} {ex+ew} {ey}Q{ex} {ey+2*eh} {ex-ew} {ey}Z"
    o.append(f'<g id="eye"><path d="{eye}" fill="{WHITE}" stroke="{INK}" stroke-width="{f(10*k)}" stroke-linejoin="round"/>')
    o.append(f'<clipPath id="{uid}-eye"><path d="{eye}"/></clipPath><g clip-path="url(#{uid}-eye)">')
    o.append(f'<circle cx="{ex}" cy="{ey}" r="{r}" fill="{AMBER}" stroke="{INK}" stroke-width="{f(8*k)}"/>')
    if not small:
        o.append(f'<circle cx="{ex}" cy="{ey}" r="{r-14}" fill="none" stroke="{GOLD_D}" stroke-width="4"/>')
    if tiny:
        o.append(f'<circle cx="{ex}" cy="{ey}" r="{r*0.42}" fill="{INK}"/>')
    else:
        o.append(nozzle(ex, ey + 4, r * (0.95 if small else 0.85), INK))
    if not small:
        o.append(f'<circle cx="{ex+20}" cy="{ey-22}" r="7.5" fill="{WHITE}"/>')
    o.append("</g></g>")
    # status light
    sr = 16 if small else 13
    if not tiny:
        o.append(f'<circle id="status" cx="200" cy="296" r="{sr}" fill="{GREEN}" stroke="{INK}" stroke-width="{f(6*k)}"/>')
    o.append("</g>")
    return "\n".join(o)


def glyphs(text, x, baseline, size, tracking=-0.01):
    font = TTFont(FONT)
    gs, cmap = font.getGlyphSet(), font.getBestCmap()
    s = size / font["head"].unitsPerEm
    ds, box, pen_x = [], None, x
    for ch in text:
        g = gs[cmap[ord(ch)]]
        sp, bp = SVGPathPen(gs, ntos=lambda v: f(v)), BoundsPen(gs)
        t = (s, 0, 0, -s, pen_x, baseline)
        g.draw(TransformPen(sp, t))
        g.draw(TransformPen(bp, t))
        ds.append(sp.getCommands())
        if bp.bounds:
            b = bp.bounds
            box = b if box is None else (min(box[0], b[0]), min(box[1], b[1]), max(box[2], b[2]), max(box[3], b[3]))
        pen_x += g.width * s + tracking * size
    return "".join(ds), box, pen_x


def wordmark(x, baseline, size, dark, lite=False):
    """Print + Warden; Lite adds a blue LITE tag under it, right-aligned with
    the ink (like the LaneTag WI-FI/USB/HUB tags). Returns svg and ink box."""
    d1, b1, x1 = glyphs("Print", x, baseline, size)
    d2, b2, x2 = glyphs("Warden", x1, baseline, size)
    box = (b1[0], min(b1[1], b2[1]), b2[2], max(b1[3], b2[3]))
    warden = (SILVER if dark else SILVER_D) if lite else GOLD
    name = "PrintWarden Lite" if lite else "PrintWarden"
    o = [f'<g id="wordmark" aria-label="{name}"><path id="word-print" fill="{LIGHT if dark else SLATE_D}" d="{d1}"/>',
         f'<path id="word-warden" fill="{warden}" d="{d2}"/>']
    if lite:
        k = size / 128
        ts, pad, h, gap = 40 * k, 16 * k, 56 * k, 18 * k
        _, _, end = glyphs("LITE", 0, 0, ts, 0.02)
        rw = end - 0.02 * ts + 2 * pad
        rx, top = box[2] - rw, box[3] + gap
        dt, _, _ = glyphs("LITE", rx + pad, top + h / 2 + 0.35 * ts, ts, 0.02)
        o.append(f'<g id="lite-tag"><rect x="{f(rx)}" y="{f(top)}" width="{f(rw)}" height="{f(h)}" rx="{f(12*k)}" fill="{BLUE}"/>'
                 f'<path fill="{WHITE}" d="{dt}"/></g>')
        box = (box[0], box[1], box[2], top + h)
    o.append("</g>")
    return "".join(o), box


def doc(vb, body, title, w=None, h=None, bg=None):
    x, y, vw, vh = vb
    w, h = w or vw, h or vh
    back = f'<rect x="{f(x)}" y="{f(y)}" width="{f(vw)}" height="{f(vh)}" fill="{bg}"/>\n' if bg else ""
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{f(x)} {f(y)} {f(vw)} {f(vh)}" width="{f(w)}" height="{f(h)}">\n'
            f"<title>{title}</title>\n{back}{body}\n</svg>\n")


def place(svg, x, y, size):
    """put a 400-unit mark so its MARK_VIEW crop lands at (x, y) with side size"""
    k = size / MARK_VIEW[2]
    return f'<g transform="translate({f(x - MARK_VIEW[0]*k)} {f(y - MARK_VIEW[1]*k)}) scale({f(k)})">{svg}</g>'


files = {}
# (file prefix, favicon prefix, metal, lite, title)
EDITIONS = [("printwarden", "", "gold", False, "PrintWarden"),
            ("printwarden-lite", "-lite", "silver", True, "PrintWarden Lite")]
PAD, MS, GAP, WS = 24, 240, 28, 112      # horizontal lockup
SMS, SWS, SGAP = 260, 96, 20             # stacked lockup

for pre, fpre, metal, lite, title in EDITIONS:
    for dark in (False, True):
        sfx = "-dark" if dark else ""
        files[f"{pre}-mark{sfx}.svg"] = doc(MARK_VIEW, mark("m", dark, metal=metal), title)
        files[f"{pre}-mark-small{sfx}.svg"] = doc(MARK_VIEW, mark("s", dark, small=True, metal=metal), title)
        files[f"{pre}-mark-tiny{sfx}.svg"] = doc(MARK_VIEW, mark("t", dark, tiny=True, metal=metal), title)

        # horizontal lockup: mark 240 high, wordmark (+ tag) centred on it
        _, box = wordmark(0, 0, WS, dark, lite)
        base = PAD + MS / 2 - (box[1] + box[3]) / 2
        wm, box = wordmark(PAD + MS + GAP - box[0], base, WS, dark, lite)
        W, H = box[2] + PAD, MS + 2 * PAD
        files[f"{pre}-logo{sfx}.svg"] = doc((0, 0, W, H), place(mark("h", dark, metal=metal), PAD, PAD, MS) + "\n" + wm, title)

        # stacked lockup: mark over the wordmark
        _, box = wordmark(0, 0, SWS, dark, lite)
        W = max(SMS, box[2] - box[0]) + 2 * PAD
        base = PAD + SMS + SGAP - box[1]
        wm, box = wordmark(W / 2 - (box[0] + box[2]) / 2, base, SWS, dark, lite)
        H = box[3] + PAD
        files[f"{pre}-logo-stacked{sfx}.svg"] = doc((0, 0, W, H), place(mark("v", dark, metal=metal), (W - SMS) / 2, PAD, SMS) + "\n" + wm, title)

    # favicon.svg: one file, follows the browser's color scheme
    files[f"favicon{fpre}.svg"] = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{" ".join(map(str, MARK_VIEW))}">\n<title>{title}</title>\n'
        '<style>.d{display:none}@media (prefers-color-scheme: dark){.l{display:none}.d{display:inline}}</style>\n'
        f'<g class="l">{mark("fl", small=True, metal=metal)}</g>\n<g class="d">{mark("fd", True, small=True, metal=metal)}</g>\n</svg>\n')

for name, svg in files.items():
    open(f"{OUT}/{name}", "w", encoding="utf-8").write(svg)

# PNG + ICO
try:
    import resvg_py
    from PIL import Image
except ImportError:
    print("resvg-py / Pillow missing: SVGs only")
    sys.exit(0)


def png(svg, w, h=None):
    h = h or w
    svg = svg.replace(svg[svg.index(' width="'):svg.index('>', svg.index(' width="'))], f' width="{w}" height="{h}"', 1)
    return bytes(resvg_py.svg_to_bytes(svg_string=svg))


def save(name, data):
    open(f"{OUT}/{name}", "wb").write(data)


for pre, fpre, metal, lite, title in EDITIONS:
    for dark in (False, True):
        sfx = "-dark" if dark else ""
        tiny = files[f"{pre}-mark-tiny{sfx}.svg"]
        small = files[f"{pre}-mark-small{sfx}.svg"]
        full = files[f"{pre}-mark{sfx}.svg"]
        imgs = []
        for s in (16, 32, 48):
            data = png(tiny if s == 16 else small, s)
            save(f"favicon{fpre}{sfx}-{s}.png", data)
            imgs.append(Image.open(io.BytesIO(data)).convert("RGBA"))
        imgs[-1].save(f"{OUT}/favicon{fpre}{sfx}.ico", sizes=[(16, 16), (32, 32), (48, 48)], append_images=imgs[:-1])
        for s in (192, 512):
            save(f"icon{fpre}{sfx}-{s}.png", png(full, s))
        # apple-touch-icon: iOS wants a solid background and some margin
        m = 180 * 0.12
        touch = doc((0, 0, 180, 180), place(mark("t", dark, metal=metal), m, m, 180 - 2 * m), title,
                    bg=BG_DARK if dark else LIGHT)
        save(f"apple-touch-icon{fpre}{sfx}.png", png(touch, 180))
        for n in (f"{pre}-logo", f"{pre}-logo-stacked"):
            svg = files[f"{n}{sfx}.svg"]
            vb = [float(v) for v in svg.split('viewBox="')[1].split('"')[0].split()]
            save(f"{n}{sfx}.png", png(svg, round(vb[2] * 2), round(vb[3] * 2)))

print("wrote", len(files), "SVGs + PNGs/ICOs to", OUT)

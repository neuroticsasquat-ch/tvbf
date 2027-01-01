"""Writes the share image as an SVG on stdout (NEU-3490, spec §3.2).

Run by generate-og-image.sh, never by hand: it takes Manrope's variable font on
stdin and the path of favicon.svg as its one argument.

Every line of text is shaped here and drawn as outlines, so the SVG holds no
<text> and the renderer needs no font. The mark is read out of favicon.svg
rather than copied, because BrandLockup.tsx already holds one copy.
"""

import io
import sys
import xml.etree.ElementTree as ET

import uharfbuzz as hb
from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.pens.transformPen import TransformPen
from fontTools.ttLib import TTFont
from fontTools.varLib import instancer

WIDTH, HEIGHT = 1200, 630
AMBER, FG, MUTED, BG = "#f5a524", "#f8fafc", "#94a3b8", "#0f1729"
TRACKING = -0.01  # em, as BrandLockup sets it

# The centre of the mark in its own units: it spans x 6-154 and y 0-136.
MARK_CENTRE = (80, 68)

# Everything is stacked and centred to fit the middle 630x630, because Slack
# shows only that square.
MARK_SCALE, MARK_Y = 1.45, 160

WORDMARK = [("TV", 600, AMBER), (" ", 600, FG), ("Binge", 600, FG), ("Friend", 300, FG)]
WORDMARK_SIZE, WORDMARK_BASELINE = 82, 355

TAGLINE = [("Track your shows.", 441), ("See what your friends", 499), ("are bingeing.", 557)]
TAGLINE_SIZE = 46

# A stretch of text in one weight and colour.
Run = tuple[str, int, str]

SVG_NS = "http://www.w3.org/2000/svg"

_font_file = sys.stdin.buffer.read()
_cuts: dict[int, tuple[TTFont, hb.Font]] = {}


def cut(weight: int) -> tuple[TTFont, hb.Font]:
    """The variable font pinned to one weight, for drawing and for shaping."""
    if weight not in _cuts:
        font = instancer.instantiateVariableFont(TTFont(io.BytesIO(_font_file)), {"wght": weight})
        font.flavor = None
        data = io.BytesIO()
        font.save(data)
        _cuts[weight] = (font, hb.Font(hb.Face(data.getvalue())))
    return _cuts[weight]


def run(
    text: str, weight: int, size: float, x: float, baseline: float, fill: str
) -> tuple[str, float]:
    """One run of text as a single outlined path, and the width it took."""
    font, shaper = cut(weight)
    scale = size / font["head"].unitsPerEm
    buffer = hb.Buffer()
    buffer.add_str(text)
    buffer.guess_segment_properties()
    hb.shape(shaper, buffer)
    glyphs, names, commands, pen_x = font.getGlyphSet(), font.getGlyphOrder(), [], x
    for info, pos in zip(buffer.glyph_infos, buffer.glyph_positions, strict=True):
        pen = SVGPathPen(glyphs)
        place = (scale, 0, 0, -scale, pen_x + pos.x_offset * scale, baseline - pos.y_offset * scale)
        glyphs[names[info.codepoint]].draw(TransformPen(pen, place))
        commands.append(pen.getCommands())
        pen_x += pos.x_advance * scale + TRACKING * size
    return f'<path fill="{fill}" d="{"".join(commands)}"/>', pen_x - x


def centred_line(parts: list[Run], size: float, baseline: float) -> str:
    """Runs laid end to end, centred on the canvas."""
    width = sum(run(text, weight, size, 0, 0, fill)[1] for text, weight, fill in parts)
    left = (WIDTH - width) / 2
    paths = []
    for text, weight, fill in parts:
        path, advance = run(text, weight, size, left, baseline, fill)
        paths.append(path)
        left += advance
    return "".join(paths)


def mark(favicon: str) -> str:
    """favicon.svg's inner group, without the tile, centred at MARK_Y."""
    ET.register_namespace("", SVG_NS)
    group = ET.parse(favicon).getroot().find(f"{{{SVG_NS}}}g")
    drawing = "".join(ET.tostring(child, encoding="unicode") for child in group)
    centre_x, centre_y = MARK_CENTRE
    return (
        f'<g transform="translate({WIDTH / 2} {MARK_Y}) scale({MARK_SCALE}) '
        f'translate({-centre_x} {-centre_y})">{drawing}</g>'
    )


wordmark = centred_line(WORDMARK, WORDMARK_SIZE, WORDMARK_BASELINE)
tagline = "".join(
    centred_line([(text, 600, MUTED)], TAGLINE_SIZE, baseline) for text, baseline in TAGLINE
)
print(
    f'<svg xmlns="{SVG_NS}" viewBox="0 0 {WIDTH} {HEIGHT}">'
    f'<rect width="{WIDTH}" height="{HEIGHT}" fill="{BG}"/>'
    f"{mark(sys.argv[1])}{wordmark}{tagline}</svg>"
)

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

# The mark's own units: its body spans x 6-154 and y 0-136.
MARK_WIDTH, MARK_CENTRE = 148, (80, 68)
MARK_SCALE = 1.35

WORDMARK = [("TV", 600, AMBER), (" ", 600, FG), ("Binge", 600, FG), ("Friend", 300, FG)]
WORDMARK_SIZE, GAP, LOCKUP_Y = 104, 36, 205

TAGLINE = [("Track your shows.", 432), ("See what your friends are bingeing.", 510)]
TAGLINE_SIZE = 58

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


def width_of(parts: list[Run], size: float) -> float:
    """The width of runs laid end to end."""
    return sum(run(text, weight, size, 0, 0, fill)[1] for text, weight, fill in parts)


def line(parts: list[Run], size: float, baseline: float, left: float) -> str:
    """Runs laid end to end from `left`."""
    paths = []
    for text, weight, fill in parts:
        path, advance = run(text, weight, size, left, baseline, fill)
        paths.append(path)
        left += advance
    return "".join(paths)


def mark(favicon: str) -> str:
    """The mark's drawing: favicon.svg's inner group, without its placement or the tile."""
    ET.register_namespace("", SVG_NS)
    group = ET.parse(favicon).getroot().find(f"{{{SVG_NS}}}g")
    return "".join(ET.tostring(child, encoding="unicode") for child in group)


def lockup(favicon: str) -> str:
    """The mark and the wordmark, centred together."""
    mark_width = MARK_WIDTH * MARK_SCALE
    left = (WIDTH - (mark_width + GAP + width_of(WORDMARK, WORDMARK_SIZE))) / 2
    centre_x, centre_y = MARK_CENTRE
    return (
        f'<g transform="translate({left + mark_width / 2} {LOCKUP_Y}) '
        f'scale({MARK_SCALE}) translate({-centre_x} {-centre_y})">{mark(favicon)}</g>'
        + line(WORDMARK, WORDMARK_SIZE, LOCKUP_Y + WORDMARK_SIZE * 0.35, left + mark_width + GAP)
    )


def tagline() -> str:
    """The tagline's two lines, each centred."""
    lines = []
    for text, baseline in TAGLINE:
        parts = [(text, 600, MUTED)]
        left = (WIDTH - width_of(parts, TAGLINE_SIZE)) / 2
        lines.append(line(parts, TAGLINE_SIZE, baseline, left))
    return "".join(lines)


print(
    f'<svg xmlns="{SVG_NS}" viewBox="0 0 {WIDTH} {HEIGHT}">'
    f'<rect width="{WIDTH}" height="{HEIGHT}" fill="{BG}"/>{lockup(sys.argv[1])}{tagline()}</svg>'
)

# NEU-3490 — Link-preview tags and a share image

**Ticket:** [NEU-3490](https://linear.app/neuroticsasquatch/issue/NEU-3490)
**Project:** tvbf: Maintenance
**Repo:** `tvbf`, the frontend half. No backend change.
**Vocabulary:** `CONTEXT.md` § Brand (**Share image**, **Tagline**, and the terms NEU-1509 added)
**Written:** 2027-01-01
**Status:** approved for implementation

---

## 1. What this is

A link to TV BingeFriend pasted into a text message, Slack, Discord or a social
post shows no preview card. At best it shows the page title. This ticket adds
the tags a preview reads and the picture it shows, so a link says what the site
is.

The same HTML answers every path (`frontend/wrangler.jsonc`,
`not_found_handling: single-page-application`), so every link to the site gets
the same card. A card that differs per show is out of scope (§6).

## 2. What is established

Measured 2027-01-01.

- `frontend/index.html` holds a `<title>`, the favicons, `theme-color`, the
  manifest link and the iOS home-screen tags.
  `grep -ciE 'og:|twitter:|name="description"' frontend/index.html` prints `0`.
- Production answers a preview fetcher with that HTML. `curl` with the user
  agents `facebookexternalhit/1.1`, `Twitterbot/1.0` and
  `Slackbot-LinkExpanding 1.0` each got `200 text/html`, 1,346 bytes, and no
  challenge page.
- Production's `robots.txt` is Cloudflare's managed one. It allows `*` and
  disallows 30-odd training crawlers. None of the preview fetchers is among
  them.
- A path that names no file answers `200 text/html` through the SPA fallback:
  `https://app.tvbingefriend.com/og-image.png` did before this ticket. A wrong
  file name in `og:image` therefore fails silently.
- A PNG in `frontend/public/` is served as `image/png` with
  `cache-control: public, max-age=0, must-revalidate` (`/icon-512.png`).
- The production origin is `https://app.tvbingefriend.com`
  (`CORS_ALLOWED_ORIGINS`, `docker-compose.prod.yml:45`).
- The frontend deploys on a merge to `main` that touches `frontend/**`, built
  by Workers Builds (`frontend/README.md` § Deployment).
- `frontend/src/manifest.test.ts` already reads `index.html` and every
  `public/*.png` through Vite imports, and has a `pngSize` helper.
- The wordmark's font is Manrope, shipped as
  `@fontsource-variable/manrope` (`manrope-latin-wght-normal.woff2`, a variable
  font). fontconfig registers that file as `Manrope ExtraLight`, and
  `rsvg-convert` in `alpine:3` drew text set in it as empty boxes. Text in the
  share image therefore cannot be left as SVG `<text>`.
- Slack's card, seen on production the same day, shows only the image's middle
  square, x 285 to 915. The first layout was about 950 px wide, so it lost most
  of the mark and both ends of the text.
- `frontend/scripts/generate-icons.sh` predates the new logo (last changed by
  NEU-1482). It strips the first and last line of `public/favicon.svg`, which
  is one line today, so it would overwrite the five icon PNGs with empty tiles.
  Nothing references it.

## 3. Decisions

### 3.1 The tags

Added to `<head>` in `frontend/index.html`, after the existing metas:

| Tag | Value |
| --- | --- |
| `meta name="description"` | Track your TV shows, discover what to watch next, and keep up with what your friends are bingeing. |
| `meta property="og:type"` | `website` |
| `meta property="og:site_name"` | TV BingeFriend |
| `meta property="og:title"` | TV BingeFriend |
| `meta property="og:description"` | the same sentence as `description` |
| `meta property="og:image"` | `https://app.tvbingefriend.com/og-image-2.png` |
| `meta property="og:image:width"` | `1200` |
| `meta property="og:image:height"` | `630` |
| `meta property="og:image:alt"` | TV BingeFriend. Track your shows. See what your friends are bingeing. |
| `meta name="twitter:card"` | `summary_large_image` |

- **The description is the login page's hero sentence**
  (`frontend/src/pages/LoginPage.tsx:70`), so the card and the page a visitor
  lands on say the same thing. Rejected: the tagline. A card would then repeat
  the image's words directly under the image.
- **No `og:url`.** The same HTML answers every path, so a fixed `og:url` would
  tell a fetcher that every deep link is the home page. Without it the fetcher
  uses the address that was shared.
- **No `twitter:title`, `twitter:description` or `twitter:image`.** X falls
  back to the `og:` values, so they would be second copies to keep in step.
- **`og:image` is written out in full**, because a fetcher needs an absolute
  address. Rejected: substituting the origin at build time from a new
  `VITE_SITE_URL`. It adds a build variable for a value with one production
  answer, and no fetcher reads a local or preview build.
- `<title>` does not change.

### 3.2 The share image

`frontend/public/og-image-2.png`, 1200×630. Tom chose this layout from a
rendered draft on 2027-01-01, after the first one shipped and Slack cropped it
(§2). Everything is centred horizontally and fits the middle 630×630:

- Background `#0f1729`, the whole canvas.
- **The mark**, its vertical centre at y = 160, drawn at 1.45× its 148×136
  units (about 215×197 px).
- **The wordmark** under it, at 82 px, its baseline at y = 355, about 557 px
  wide. "TV" is 600 weight in `#f5a524`. "Binge" is 600 and "Friend" is 300,
  both `#f8fafc`. Letter-spacing is −0.01em, as `BrandLockup` sets it.
- **The tagline**, on three lines: "Track your shows." at y = 441, "See what
  your friends" at y = 499 and "are bingeing." at y = 557. All are Manrope 600
  at 46 px in `#94a3b8`, the app's muted foreground.

**The first layout is superseded.** `og-image.png` had the mark beside a 104 px
wordmark, over a two-line tagline at 58 px. It read larger at full width, and
Slack cut it off at both sides.

**A changed picture gets a new file name**, because a preview is cached by the
image's address.

The tagline is in the image because a text message shows the image, the title
and the domain, and never the description. Rejected: the lockup alone, which
leaves a text-message preview saying only the name, and the mark alone.

**Brand amber** stays where the glossary says it goes: the mark and the
wordmark's "TV".

### 3.3 The generator

Two new files, run by hand, never at build time:

- `frontend/scripts/generate-og-image.sh`: the entry point.
- `frontend/scripts/og_image.py`: writes the share image as an SVG on stdout.

What the pair does:

1. Reads `manrope-latin-wght-normal.woff2` out of the running `tvbf-frontend`
   container's `node_modules`, so the image uses the font file the site ships.
2. Runs `og_image.py` in a throwaway `python:3.13-slim` container with
   `fonttools`, `brotli` and `uharfbuzz` pinned to exact versions. The script
   cuts the font at each weight, shapes each line, and writes every glyph as an
   outline. The SVG holds no `<text>`, so rendering needs no font.
3. Reads the mark's drawing from `public/favicon.svg`'s inner group. It is not
   copied into the script: `BrandLockup` already holds one copy, and a third
   would drift.
4. Pipes the SVG through `rsvg-convert -w 1200 -h 630` in `alpine:3` and
   redirects the PNG into `public/og-image-2.png` **on the host side of the
   pipe**.

The appendix holds the script that produced the approved draft. The versions
it ran on: fonttools 4.69.1, brotli 1.2.1, uharfbuzz 0.57.0, Python 3.13.18,
rsvg-convert 2.63.4.

- **Write through stdout, never `chown`.** `generate-icons.sh` wrote into a
  mounted folder and ran `chown "$(id -u):$(id -g)"` inside the container.
  Under rootless Docker, which kumadrome runs, that hands the file to a
  sub-uid the invoking user cannot write. A file the host shell creates is the
  invoking user's everywhere.
- **The SVG is not committed.** It is the script's intermediate, about 70 KB of
  outlines nobody reads. The script and the PNG are committed.
- Rejected: committing only the PNG, as NEU-1509 did with the icons. Changing
  the tagline would then mean rebuilding the drawing from nothing.
- Rejected: mounting Manrope into the render container and keeping `<text>`.
  It is what failed (§2).
- The script's header says what it is for, that it is a one-off, what it needs
  (Docker, `task up`), and to commit the PNG after a run.

### 3.4 `generate-icons.sh` is deleted

`frontend/scripts/generate-icons.sh` goes in this ticket (Tom's call,
2027-01-01). It can only blank the icons (§2), and nothing references it. The
icons' sources stay where NEU-1509 put them: `public/favicon.svg` and
`public/icon-maskable.svg`.

### 3.5 The test

One new case in the `index.html` block of `frontend/src/manifest.test.ts`,
named `declares the link-preview tags`:

- every tag in §3.1 is present with its value;
- `description` and `og:description` are equal;
- `og:image` is `https://app.tvbingefriend.com/og-image-2.png`, and
  `pngSize("/og-image-2.png")` is `1200x630`, which also proves the file exists;
- there is no `meta[property="og:url"]`, so the §3.1 decision is not undone by
  someone tidying up.

`pngSize` and the `pngs` glob are reused as they are. The case reads static
files only: no render, no network.

### 3.6 Docs

- `CONTEXT.md` § Brand gained **Share image** and **Tagline** with this spec.
- `.claude/docs/frontend.md` § Conventions gains one bullet: the link-preview
  tags are static in `index.html`, every path gets the same card, there is no
  `og:url` and why, and `public/og-image-2.png` comes from
  `scripts/generate-og-image.sh`.

## 4. Acceptance criteria

1. `task fe:test -- src/manifest.test.ts` passes, including
   `declares the link-preview tags`.
2. `frontend/public/og-image-2.png` is a 1200×630 PNG that matches §3.2, and
   running `frontend/scripts/generate-og-image.sh` reproduces it.
3. `frontend/scripts/generate-icons.sh` no longer exists, and
   `grep -rn generate-icons` over the repo, `node_modules` aside, finds only
   this spec.
4. After the deploy,
   `curl -s https://app.tvbingefriend.com/ | grep -c 'property="og:'` prints
   `8`.
5. After the deploy,
   `curl -s https://app.tvbingefriend.com/ | grep -c 'name="description"'`
   prints `1`.
6. After the deploy, `curl -sI https://app.tvbingefriend.com/og-image-2.png`
   answers `200` with `content-type: image/png`.
7. `https://app.tvbingefriend.com/?v=neu-3490-2` pasted into a text message and
   into Slack shows a card with the title and the share image. Slack also
   shows the description.
8. `https://app.tvbingefriend.com/login?v=neu-3490-2` pasted the same way shows
   the same card and opens the login page, not the home page.

## 5. Verification

Every check runs in one sitting once the change is deployed. None waits on a
schedule.

- Criteria 1 to 3 are checked before the merge.
- Criteria 4 to 6 are `curl` against production, read-only, as soon as Workers
  Builds has deployed the merge.
- Criteria 7 and 8 need a person, because a preview is drawn by Slack's
  fetcher and by the sender's phone. The `?v=` query makes the address one
  nobody has pasted before, so a cached empty preview cannot answer.
- If 4 to 6 pass and a paste shows no card, the cause is not this change. Look
  in Cloudflare's security events for a blocked fetcher.

## 6. Out of scope

- **Per-show previews**: a show link unfurling with its poster and name. It
  needs a Worker script, and a public read of a show's name and poster, since
  browse sits behind login.
- **Per-page `document.title`.**
- **Search work**: `robots.txt`, a sitemap, structured data.
- **Regenerating the icons**, or a replacement for `generate-icons.sh`.

## Appendix: the draft generator

The script that drew the first approved draft, before the stacked layout (§3.2)
replaced it. It takes the font file, then a file holding the mark's inner group.
`og_image.py` starts from this and reads the mark out of `favicon.svg` itself.

```python
import io
import sys

import uharfbuzz as hb
from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.pens.transformPen import TransformPen
from fontTools.ttLib import TTFont
from fontTools.varLib import instancer

FONT, MARK = sys.argv[1], open(sys.argv[2]).read()
AMBER, FG, MUTED, BG = "#f5a524", "#f8fafc", "#94a3b8", "#0f1729"
TRACKING = -0.01  # em, as BrandLockup sets it
_cuts = {}


def cut(weight):
    """The variable font pinned to one weight, for drawing and for shaping."""
    if weight not in _cuts:
        font = instancer.instantiateVariableFont(TTFont(FONT), {"wght": weight})
        font.flavor = None
        data = io.BytesIO()
        font.save(data)
        _cuts[weight] = (font, hb.Font(hb.Face(data.getvalue())))
    return _cuts[weight]


def run(text, weight, size, x, baseline, fill):
    """One run of text as a single outlined path, and the width it took."""
    font, shaper = cut(weight)
    scale = size / font["head"].unitsPerEm
    buffer = hb.Buffer()
    buffer.add_str(text)
    buffer.guess_segment_properties()
    hb.shape(shaper, buffer)
    glyphs, names, commands, pen_x = font.getGlyphSet(), font.getGlyphOrder(), [], x
    for info, pos in zip(buffer.glyph_infos, buffer.glyph_positions):
        pen = SVGPathPen(glyphs)
        place = (scale, 0, 0, -scale, pen_x + pos.x_offset * scale, baseline - pos.y_offset * scale)
        glyphs[names[info.codepoint]].draw(TransformPen(pen, place))
        commands.append(pen.getCommands())
        pen_x += pos.x_advance * scale + TRACKING * size
    return f'<path fill="{fill}" d="{"".join(commands)}"/>', pen_x - x


def line(parts, size, baseline, left=None):
    """Runs laid end to end, centred on x=600 unless `left` is given."""
    width = sum(run(text, weight, size, 0, 0, fill)[1] for text, weight, fill in parts)
    x = 600 - width / 2 if left is None else left
    out = []
    for text, weight, fill in parts:
        path, advance = run(text, weight, size, x, baseline, fill)
        out.append(path)
        x += advance
    return "".join(out), width


WORDMARK = [("TV", 600, AMBER), (" ", 600, FG), ("Binge", 600, FG), ("Friend", 300, FG)]
MARK_SCALE, WORDMARK_SIZE, GAP, LOCKUP_Y = 1.35, 104, 36, 205

mark_width = 148 * MARK_SCALE
_, wordmark_width = line(WORDMARK, WORDMARK_SIZE, 0)
left = 600 - (mark_width + GAP + wordmark_width) / 2
mark = (
    f'<g transform="translate({left + mark_width / 2} {LOCKUP_Y}) '
    f'scale({MARK_SCALE}) translate(-80 -68)">{MARK}</g>'
)
wordmark, _ = line(WORDMARK, WORDMARK_SIZE, LOCKUP_Y + WORDMARK_SIZE * 0.35, left + mark_width + GAP)
first, _ = line([("Track your shows.", 600, MUTED)], 58, 432)
second, _ = line([("See what your friends are bingeing.", 600, MUTED)], 58, 510)

print(
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1200 630">'
    f'<rect width="1200" height="630" fill="{BG}"/>{mark}{wordmark}{first}{second}</svg>'
)
```

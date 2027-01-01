#!/bin/sh
# Regenerates public/og-image-2.png, the share image a link preview shows (NEU-3490).
#
# One-off: the PNG is committed and nothing runs this at build time. Re-run it
# after changing the tagline or the layout (both in og_image.py) or the mark
# (public/favicon.svg), and commit the PNG. Give a changed picture a new file
# name here, in index.html and in manifest.test.ts: previews cache by address.
#
# It needs Docker and a running tvbf-frontend container (`task up`), whose
# node_modules hold the Manrope file the site ships.
set -eu
cd "$(dirname "$0")/.."

out=public/og-image-2.png
trap 'rm -f "$out.tmp"' EXIT

# The host shell writes the file, so it belongs to whoever runs this, under
# rootless Docker too. The rename keeps a failed run from emptying the PNG.
docker compose exec -T tvbf-frontend \
  cat node_modules/@fontsource-variable/manrope/files/manrope-latin-wght-normal.woff2 |
  docker run --rm -i \
    -v "$PWD/scripts/og_image.py:/og_image.py:ro" \
    -v "$PWD/public/favicon.svg:/favicon.svg:ro" \
    python:3.13-slim sh -euc '
      pip install --quiet --root-user-action=ignore --disable-pip-version-check \
        fonttools==4.69.1 brotli==1.2.1 uharfbuzz==0.57.0 </dev/null >&2
      python /og_image.py /favicon.svg
    ' |
  docker run --rm -i alpine:3 sh -euc '
    apk add --no-cache rsvg-convert </dev/null >/dev/null
    rsvg-convert -w 1200 -h 630
  ' >"$out.tmp"
mv "$out.tmp" "$out"

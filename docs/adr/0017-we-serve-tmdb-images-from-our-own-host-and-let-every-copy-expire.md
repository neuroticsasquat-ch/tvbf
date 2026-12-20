# We serve TMDB's images from our own host, and let every copy expire

**Status:** accepted (2026-12-20). Not yet built: nothing changes in production until the
*tvbf: Self-Hosted Images* project lands.
**Context:** the project spec (`docs/specs/tvbf-self-hosted-images-project-spec.md`);
Backlotter's ADR-0036, which this record follows and departs from where tvbf differs;
ADR-0010, which made the backend compose every image URL.

Every poster, still, headshot and provider logo in tvbf loads from `image.tmdb.org`, so its
outages are ours and every visitor's browser contacts it. TMDB's API terms (last updated
2023-10-20) bar caching any of their content for longer than 6 months, bar derivatives, and
require cached content to be deleted when access ends.

## Decision

1. **`images.tvbingefriend.com` serves every image** the API composes, from an R2 bucket, on a
   Worker of its own (`tvbf-images`). An image it does not hold is fetched from TMDB, stored
   and returned in the same request.
2. **The whole catalog is stored ahead of time, at the sizes lists use.** A daily job stores
   posters at w342 and w185, stills at w300, headshots at w185 and logos at w92 for every row
   with an image (tombstoned shows left out). The large sizes behind `image_original` are
   stored only on demand.
3. **No copy is permanent.** The job renews a stored image the catalog still names at 120 days,
   the bucket deletes anything at 150, and a browser may keep it for 30: 180 days at most.
4. **The bucket is the only record of what is stored.** The job lists it and compares it with
   the catalog. There is no table.
5. **TMDB's own sizes are stored unchanged,** and `image_original` stops meaning TMDB's
   `original` for posters (w780) and headshots (h632). Stills keep `original`, because TMDB
   offers nothing between w300 and it.

## Considered options

- **The site's Worker serves the image host, as Backlotter's does.** tvbf's frontend Worker is
  assets-only (NEU-1629): it runs no script. Giving it one, and a hostname guard so the image
  host never serves the SPA, costs more than a second Worker of about a hundred lines, and a
  bad SPA deploy would break images, in sent notifications too.
- **Only the working set ahead of time** (tracked shows, popular posters). About 100k files
  instead of 2.66M, but a TMDB outage would blank browse and search for the long tail.
- **Every size ahead of time, originals included.** Stills at `original` alone would be about
  500 GB.
- **One host shared with Backlotter.** People overlap, but it would reshape a project already
  under way for a saving of a few GB.
- **Falling back to TMDB from the browser when our host fails.** It brings back the contact
  this removes. The rollback is a revert.

## Consequences

- tvbf still depends on TMDB for images: an outage of more than 30 days starts to lose them,
  and the large images on the person and episode pages are lost sooner for anything nobody
  opened in the last 150 days.
- The first fill takes about five weeks of daily runs. Until it finishes, an outage blanks
  whatever the bucket has not reached.
- Expiry looks like waste, since an image path never changes its content. It is there for the
  terms. Do not lengthen it without reading them again.
- Anyone can make the host store any TMDB image at an allowed size. Each copy expires, and the
  storage costs about $0.015 a GB-month, so nothing is built against it.

"""The API and the worker must compose image URLs on the same host.

The worker composes the push icons and the API everything else; a prod compose file that
lost the variable would quietly send one of them back to `image.tmdb.org` (NEU-3281, project
spec IM-10). The files are read as text, which is all that is needed to see one line.
"""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
IMAGE_HOST = "https://images.tvbingefriend.com"


@pytest.mark.parametrize("name", ["docker-compose.prod.yml", "docker-compose.worker.yml"])
def test_prod_compose_files_point_image_urls_at_our_host(name: str):
    text = (ROOT / name).read_text()
    match = re.search(r'^\s+TMDB_IMAGE_BASE_URL:\s*"([^"]*)"', text, re.MULTILINE)
    assert match is not None, f"{name} does not set TMDB_IMAGE_BASE_URL"
    assert match.group(1) == IMAGE_HOST

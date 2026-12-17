"""Local-change detection for the Esri World Imagery Wayback archive (Qt-free core).

This module implements the same algorithm as Esri's official ``@esri/wayback-core``
library (Apache-2.0, https://github.com/Esri/wayback-core), so the QGIS plugin can
offer the same "local changes" filter as the Esri Living Atlas web app:

1.  The public Wayback configuration file (``waybackconfig.json``) maps every
    release number to the WMTS layer identifier (``WB_YYYY_RXX``) advertised by
    the capabilities document, plus the per-release tile URL template.
2.  The MapServer ``tilemap`` endpoint is walked backwards from the most recent
    release.  For one release it answers: does the tile covering the current
    view contain local changes relative to this release, which release actually
    holds them (``select``), and the tile size in bytes (``size``).
3.  Releases whose tile image is unchanged are removed.  Candidates are grouped
    into runs of identical tile size first, so only runs that could plausibly
    hold a duplicate ever need an image comparison (strict mode).  At zoom level
    11 and below duplicates are skipped entirely, as in the reference
    implementation.

Everything here is pure Python (no QGIS / Qt) so it can be unit-tested with a
plain interpreter.  Network access lives in :mod:`local_changes_service`.
"""

from __future__ import annotations

import json
import math
import re
import secrets
from dataclasses import dataclass
from datetime import date
from typing import Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

#: Public configuration file published by the Wayback service.
WAYBACK_CONFIG_URL = (
    "https://s3-us-west-2.amazonaws.com/config.maptiles.arcgis.com/waybackconfig.json"
)

#: Sub-domains the Wayback service serves tiles from (any one of them works).
WAYBACK_SUBDOMAINS = ("wayback", "wayback-a", "wayback-b")

#: Hosts tile downloads may target. The tile URL template comes from the remote
#: configuration file, so it is validated to avoid server-side request forgery.
ALLOWED_TILE_HOSTS = ("arcgis.com",)

#: MapServer base URL template used for ``tilemap`` requests.
WAYBACK_MAPSERVER_TEMPLATE = (
    "https://{subdomain}.maptiles.arcgis.com/arcgis/rest/services/"
    "World_Imagery/MapServer"
)

#: Width of the whole world in Web-Mercator metres (2 * pi * 6378137).
WORLD_WIDTH_METERS = 40075016.68557849

#: Tile level bounds used by the service (GoogleMapsCompatible goes to 23;
#: 22 keeps us comfortably inside every tile matrix set).
MIN_TILE_LEVEL = 0
MAX_TILE_LEVEL = 22

#: Zoom level and below where the reference implementation skips duplicate
#: removal entirely (few changes at low zoom, so duplicates are unlikely).
DEDUPE_SKIP_LEVEL = 11

_DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")


class LocalChangesError(Exception):
    """Raised when a Wayback endpoint document cannot be interpreted."""


# --------------------------------------------------------------------- geometry
def long2tile(longitude: float, level: int) -> int:
    """Web-Mercator tile column for *longitude* at *level* (0-based)."""
    return int(math.floor(((longitude + 180.0) / 360.0) * (2 ** level)))


def lat2tile(latitude: float, level: int) -> int:
    """Web-Mercator tile row for *latitude* at *level* (0-based, north to south)."""
    clamped = max(min(latitude, 85.0511287798066), -85.0511287798066)
    radians = math.radians(clamped)
    n = (1.0 - math.log(math.tan(radians) + 1.0 / math.cos(radians)) / math.pi) / 2.0
    n = max(0.0, min(n, 1.0))  # floating point can push the pole limit slightly past zero
    return int(math.floor(n * (2 ** level)))


def level_for_view(view_width_meters: float, canvas_width_px: int) -> Optional[int]:
    """Map a QGIS view to a Web-Mercator tile level.

    ``view_width_meters`` is the full canvas extent width expressed in
    Web-Mercator metres; ``canvas_width_px`` is the canvas size in pixels.
    The result matches the zoom convention used by the web app, where the world
    is 256 px wide at level 0.
    """
    if view_width_meters is None or canvas_width_px is None:
        return None
    if view_width_meters <= 0 or canvas_width_px <= 0:
        return None
    world_pixels = canvas_width_px / (256.0 * view_width_meters / WORLD_WIDTH_METERS)
    if world_pixels <= 0:
        return None
    level = int(round(math.log2(world_pixels)))
    return max(MIN_TILE_LEVEL, min(MAX_TILE_LEVEL, level))


# ---------------------------------------------------------------------- config
@dataclass(frozen=True)
class WaybackConfigRelease:
    """One release entry from the public Wayback configuration file."""

    release_number: int
    layer_identifier: Optional[str]
    item_title: str
    item_url: str
    release_date: Optional[date]


def _parse_date(text: Optional[str]) -> Optional[date]:
    match = _DATE_RE.search(text or "")
    if not match:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def parse_config(data: bytes) -> List[WaybackConfigRelease]:
    """Parse ``waybackconfig.json`` into a newest-first release list.

    Keys that are not release numbers and entries without a usable shape are
    ignored, mirroring the reference implementation.
    """
    if not data:
        raise LocalChangesError("The Wayback configuration file was empty.")
    try:
        payload = json.loads(data.decode("utf-8", "replace"))
    except ValueError as exc:
        raise LocalChangesError(f"Malformed Wayback configuration JSON: {exc}") from exc
    if not isinstance(payload, dict):
        raise LocalChangesError("The Wayback configuration file is not a JSON object.")

    releases: List[WaybackConfigRelease] = []
    seen = set()
    for key, value in payload.items():
        try:
            release_number = int(str(key).strip())
        except (TypeError, ValueError):
            continue
        if release_number in seen or not isinstance(value, dict):
            continue
        title = str(value.get("itemTitle") or "")
        releases.append(WaybackConfigRelease(
            release_number=release_number,
            layer_identifier=value.get("layerIdentifier") or None,
            item_title=title,
            item_url=str(value.get("itemURL") or ""),
            release_date=_parse_date(title),
        ))
        seen.add(release_number)

    if not releases:
        raise LocalChangesError("No Wayback releases were found in the configuration file.")

    # Newest first (same order the reference implementation uses).
    releases.sort(key=lambda r: (r.release_date or date.min, r.release_number), reverse=True)
    return releases


def previous_release_number(
    releases: Sequence[WaybackConfigRelease], release_number: int
) -> Optional[int]:
    """Return the release that directly precedes *release_number* in the newest-first order."""
    for index, release in enumerate(releases):
        if release.release_number == release_number:
            if index + 1 < len(releases):
                return releases[index + 1].release_number
            return None
    return None


def tile_url_for(
    release: WaybackConfigRelease, level: int, row: int, column: int
) -> str:
    """Substitute the tile placeholders in a release's tile URL template.

    Returns an empty string when the template does not point at an HTTPS
    ``arcgis.com`` host, so a tampered configuration cannot redirect requests.
    """
    url = (
        release.item_url.replace("{level}", str(level))
        .replace("{row}", str(row))
        .replace("{col}", str(column))
    )
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not any(
            host == domain or host.endswith("." + domain) for domain in ALLOWED_TILE_HOSTS):
        return ""
    if url.startswith("https://wayback.maptiles.arcgis.com"):
        # Rotate across the service sub-domains, as the reference library does.
        url = url.replace("wayback", secrets.choice(WAYBACK_SUBDOMAINS), 1)
    return url


# --------------------------------------------------------------------- tilemap
@dataclass(frozen=True)
class TilemapResult:
    """Interpreted answer of one ``tilemap`` request."""

    has_local_change: bool
    local_release_number: Optional[int]
    tile_size: int


def parse_tilemap(data: bytes) -> TilemapResult:
    """Parse a ``tilemap`` JSON answer.

    ``data[0]`` truthy means the tile changed in some release relative to the
    one asked about; ``select[0]`` is the closest release that holds the change
    (missing means the requested release itself); ``size[0]`` is the tile size
    in bytes.
    """
    if not data:
        raise LocalChangesError("The Wayback tilemap service returned an empty response.")
    try:
        payload = json.loads(data.decode("utf-8", "replace"))
    except ValueError as exc:
        raise LocalChangesError(f"Malformed Wayback tilemap response: {exc}") from exc
    if not isinstance(payload, dict):
        raise LocalChangesError("The Wayback tilemap response is not a JSON object.")

    data_field = payload.get("data") or []
    has_change = bool(data_field and data_field[0])

    local: Optional[int] = None
    select_field = payload.get("select") or []
    if select_field:
        try:
            local = int(str(select_field[0]).strip())
        except (TypeError, ValueError):
            local = None

    size = 0
    size_field = payload.get("size") or []
    if size_field:
        try:
            size = int(size_field[0])
        except (TypeError, ValueError):
            size = 0

    return TilemapResult(has_change, local, max(size, 0))


# ----------------------------------------------------------------------- dedup
@dataclass(frozen=True)
class LocalCandidate:
    """A release reported by the tilemap walk as having local changes."""

    release_number: int
    tile_size: int


def group_candidates(
    candidates: Sequence[LocalCandidate], level: int
) -> List[List[LocalCandidate]]:
    """Group consecutive equal-size runs (candidates are newest first).

    At :data:`DEDUPE_SKIP_LEVEL` and below every candidate is its own group
    (kept as-is), matching the reference implementation.
    """
    if len(candidates) <= 1 or level <= DEDUPE_SKIP_LEVEL:
        return [[candidate] for candidate in candidates]
    groups: List[List[LocalCandidate]] = []
    for candidate in candidates:
        if groups and groups[-1][-1].tile_size == candidate.tile_size:
            groups[-1].append(candidate)
        else:
            groups.append([candidate])
    return groups


def boundary_release_numbers(groups: Sequence[Sequence[LocalCandidate]]) -> List[int]:
    """Release numbers whose tile image the strict fast path must fetch."""
    needed: List[int] = []
    for group in groups:
        if len(group) < 2:
            continue
        needed.append(group[0].release_number)  # newest of the run
        needed.append(group[-1].release_number)  # oldest of the run
    return needed


def groups_needing_full_check(
    groups: Sequence[Sequence[LocalCandidate]], images: Dict[int, bytes]
) -> List[List[LocalCandidate]]:
    """Multi-candidate groups whose boundary images differ (or are missing)."""
    result: List[List[LocalCandidate]] = []
    for group in groups:
        if len(group) < 2:
            continue
        newest = images.get(group[0].release_number)
        oldest = images.get(group[-1].release_number)
        if newest is None or oldest is None or newest != oldest:
            result.append(group)
    return result


def finalize_dedup(
    groups: Sequence[Sequence[LocalCandidate]],
    images: Dict[int, bytes],
    strict: bool,
) -> List[int]:
    """Reduce candidate groups to the unique release numbers.

    Non-strict (default): a run of equal tile sizes keeps only its oldest
    member, without downloading any image.  Strict: boundary images are
    compared first; when they differ the whole run is walked oldest-to-newest
    and only images that differ from the previously kept one are retained.
    Missing images are always kept (safe fallback, as in the reference code).
    """
    kept: List[int] = []
    for group in groups:
        if len(group) == 1:
            kept.append(group[0].release_number)
            continue
        if not strict:
            kept.append(group[-1].release_number)
            continue
        newest = images.get(group[0].release_number)
        oldest = images.get(group[-1].release_number)
        if newest is not None and oldest is not None and newest == oldest:
            kept.append(group[-1].release_number)
            continue
        kept_in_group: List[int] = []
        for candidate in reversed(group):  # oldest -> newest
            image = images.get(candidate.release_number)
            if kept_in_group:
                last_image = images.get(kept_in_group[-1])
                if image is not None and last_image is not None and image == last_image:
                    continue
            kept_in_group.append(candidate.release_number)
        kept.extend(kept_in_group)
    return kept


# ---------------------------------------------------------------------- result
@dataclass(frozen=True)
class LocalChangeResult:
    """Outcome of a local-change analysis for one tile."""

    layer_identifiers: Tuple[str, ...]
    level: int
    row: int
    column: int
    center_longitude: float
    center_latitude: float
    strict: bool
    partial: bool

    @property
    def local_identifier_set(self) -> frozenset:
        return frozenset(self.layer_identifiers)

    @property
    def has_results(self) -> bool:
        return bool(self.layer_identifiers)

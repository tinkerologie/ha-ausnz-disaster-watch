"""CAP 1.2 (Common Alerting Protocol) parsing and pure-Python area geometry.

Agencies publish warnings as CAP documents whose affected area is a union of polygons and
circles in ``lat,lon`` order. Distances here are "distance to the area": 0 when the point is
inside any shape, otherwise the distance to the nearest edge. No geometry dependency is used.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
import html
from itertools import pairwise
import logging
import math
from typing import TYPE_CHECKING

import defusedxml.ElementTree as ET

from custom_components.ausnz_disaster_watch.models import SourceGeometry

from .base import BaseHazardProvider, ProviderUnavailableError, is_safe_public_url

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element

_LOGGER = logging.getLogger(__name__)

CAP_NS = {"cap": "urn:oasis:names:tc:emergency:cap:1.2"}
CAP_FETCH_CONCURRENCY = 4
EARTH_RADIUS_KM = 6371.0088

type LatLon = tuple[float, float]


@dataclass(slots=True, frozen=True)
class CapArea:
    """One ``<area>`` block: description, shapes and geocodes."""

    description: str
    polygons: tuple[tuple[LatLon, ...], ...]
    circles: tuple[tuple[float, float, float], ...]  # (lat, lon, radius_km)
    geocodes: tuple[tuple[str, str], ...]  # (valueName, value), e.g. ("AMOC-AreaCode", "QLD_PW008")


@dataclass(slots=True, frozen=True)
class CapAlert:
    """The fields of a CAP 1.2 alert that hazard providers use."""

    identifier: str
    sent: datetime | None
    status: str
    msg_type: str
    references: tuple[str, ...]  # identifiers for consumers that display references
    event: str
    headline: str
    severity: str
    urgency: str
    onset: datetime | None
    expires: datetime | None
    web: str
    areas: tuple[CapArea, ...]
    description: str = ""
    scope: str = ""
    instruction: str = ""
    sender: str = ""
    reference_keys: tuple[tuple[str, str], ...] = ()
    parameters: tuple[tuple[str, str], ...] = ()  # (valueName, value), e.g. ("ColourCode", "Orange")

    @property
    def has_geometry(self) -> bool:
        """Return True if any area has a polygon or circle."""
        return any(area.polygons or area.circles for area in self.areas)

    def parameter(self, name: str) -> str:
        """Return the first ``<parameter>`` value named ``name`` (case-insensitive), or ``""``."""
        return next((value for key, value in self.parameters if key.lower() == name.lower()), "")

    @property
    def area_description(self) -> str:
        """Return the affected area descriptions joined for display."""
        return "; ".join(area.description for area in self.areas if area.description)


def _text(element: Element | None, path: str) -> str:
    if element is None:
        return ""
    return (element.findtext(path, "", CAP_NS) or "").strip()


def _parse_polygon(text: str) -> tuple[LatLon, ...] | None:
    """Parse ``"lat,lon lat,lon ..."``; malformed tokens are skipped, <3 points is no polygon."""
    points: list[LatLon] = []
    for token in text.split():
        try:
            lat_s, lon_s = token.split(",", 1)
            lat, lon = float(lat_s), float(lon_s)
        except ValueError:
            continue
        if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
            points.append((lat, lon))
    return tuple(points) if len(points) >= 3 else None


def _parse_circle(text: str) -> tuple[float, float, float] | None:
    """Parse ``"lat,lon radius_km"``."""
    try:
        centre, radius_s = text.split()
        lat_s, lon_s = centre.split(",", 1)
        lat, lon, radius = float(lat_s), float(lon_s), float(radius_s)
    except ValueError:
        return None
    if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0 and radius >= 0:
        return (lat, lon, radius)
    return None


def parse_cap(xml_text: str) -> CapAlert | None:
    """Parse a CAP 1.2 document; return None for malformed XML or a document without ``<alert>``.

    Text that is itself still entity-escaped (``&lt;alert ...``), as some Atom feeds embed
    it, is unescaped first.
    """
    text = xml_text.strip()
    if text.startswith("&lt;"):
        text = html.unescape(text)
    try:
        root = ET.fromstring(text)
    except (ET.ParseError, ValueError):
        return None
    return cap_from_element(root)


def cap_from_element(root: Element) -> CapAlert | None:
    """Build a CapAlert from a parsed ``<alert>`` element or any element containing one."""
    alert = root if root.tag == f"{{{CAP_NS['cap']}}}alert" else root.find(".//cap:alert", CAP_NS)
    if alert is None:
        return None

    infos = alert.findall("cap:info", CAP_NS)
    info = next(
        (i for i in infos if _text(i, "cap:language").lower().startswith("en")),
        infos[0] if infos else None,
    )

    areas: list[CapArea] = []
    if info is not None:
        for area in info.findall("cap:area", CAP_NS):
            polygons = tuple(
                polygon
                for el in area.findall("cap:polygon", CAP_NS)
                if (polygon := _parse_polygon(el.text or "")) is not None
            )
            circles = tuple(
                circle
                for el in area.findall("cap:circle", CAP_NS)
                if (circle := _parse_circle(el.text or "")) is not None
            )
            geocodes = tuple(
                (_text(code, "cap:valueName"), _text(code, "cap:value")) for code in area.findall("cap:geocode", CAP_NS)
            )
            areas.append(CapArea(_text(area, "cap:areaDesc"), polygons, circles, geocodes))

    # references: whitespace-separated "sender,identifier,sent" triples
    references = tuple(
        (parts[0], parts[1])
        for ref in _text(alert, "cap:references").split()
        if len(parts := ref.split(",")) == 3 and all(parts)
    )
    parse = BaseHazardProvider.parse_datetime
    return CapAlert(
        identifier=_text(alert, "cap:identifier"),
        sent=parse(_text(alert, "cap:sent")),
        status=_text(alert, "cap:status"),
        scope=_text(alert, "cap:scope"),
        instruction=_text(info, "cap:instruction"),
        msg_type=_text(alert, "cap:msgType"),
        references=tuple(identifier for _, identifier in references),
        reference_keys=references,
        sender=_text(alert, "cap:sender"),
        event=_text(info, "cap:event"),
        headline=_text(info, "cap:headline"),
        severity=_text(info, "cap:severity"),
        urgency=_text(info, "cap:urgency"),
        onset=parse(_text(info, "cap:onset")),
        expires=parse(_text(info, "cap:expires")),
        web=_text(info, "cap:web"),
        areas=tuple(areas),
        description=_text(info, "cap:description"),
        parameters=tuple(
            (_text(param, "cap:valueName"), _text(param, "cap:value"))
            for param in (info.findall("cap:parameter", CAP_NS) if info is not None else ())
        ),
    )


def is_public_actual(alert: CapAlert) -> bool:
    """Return whether a message can affect the public alert snapshot."""
    return alert.status.casefold() == "actual" and alert.scope.casefold() in ("", "public")


def is_current_public_alert(alert: CapAlert, now: datetime) -> bool:
    """Return whether a public alert or update is still active."""
    return (
        is_public_actual(alert)
        and alert.msg_type.casefold() in ("", "alert", "update")
        and (alert.expires is None or alert.expires > now)
    )


def superseded_alerts(alerts: Iterable[CapAlert]) -> set[tuple[str, str]]:
    """Resolve updates and cancellations within one publisher's alert group."""
    return {
        reference
        for alert in alerts
        if is_public_actual(alert) and alert.msg_type.casefold() in ("update", "cancel")
        for reference in alert.reference_keys
        if reference != (alert.sender, alert.identifier)
    }


class CapDocumentCache:
    """CAP documents referenced by a feed, fetched once each and kept while the feed lists them.

    Feeds such as BoM's WMO RSS and MetService's RSS list pointers to CAP documents. Only
    parsed alerts are cached. A document that fails to download, or downloads but is not CAP
    (for example an HTTP 200 error page), is retried on the next poll.

    If any document is missing the load raises ProviderUnavailableError: it could be the update
    or cancellation that supersedes a cached one, so a partial set would be read as fresh data.
    The coordinator then keeps the last good hazards (#16).
    """

    def __init__(self, label: str) -> None:
        """Initialise an empty cache; ``label`` names the documents in log messages."""
        self._label = label
        self._documents: dict[str, CapAlert] = {}

    def __len__(self) -> int:
        """Return the number of cached alerts."""
        return len(self._documents)

    def prune(self, live_keys: set[str]) -> None:
        """Forget documents whose feed entries have gone."""
        for key in list(self._documents):
            if key not in live_keys:
                del self._documents[key]

    async def async_load[T](
        self, fetch: Callable[[str], Awaitable[str]], entries: list[tuple[T, str, str]]
    ) -> list[tuple[T, CapAlert]]:
        """Return ``(payload, alert)`` for each ``(payload, key, url)`` whose document is usable."""
        semaphore = asyncio.Semaphore(CAP_FETCH_CONCURRENCY)
        failed: list[str] = []

        async def load(payload: T, key: str, url: str) -> tuple[T, CapAlert] | None:
            if key not in self._documents:
                if not url or not is_safe_public_url(url, allow_http=True):
                    if url:
                        _LOGGER.debug("%s rejected unsafe URL %s", self._label, url)
                    return None
                async with semaphore:
                    try:
                        document = await fetch(url)
                    except ProviderUnavailableError as err:
                        _LOGGER.debug("%s %s unavailable: %s", self._label, url, err)
                        failed.append(url)
                        return None
                alert = parse_cap(document)
                if alert is None:
                    _LOGGER.debug("%s %s is not a CAP alert", self._label, url)
                    failed.append(url)
                    return None
                self._documents[key] = alert
            return (payload, self._documents[key])

        results = await asyncio.gather(*(load(payload, key, url) for payload, key, url in entries))
        if failed:
            raise ProviderUnavailableError(f"{len(failed)} {self._label}(s) unavailable")
        return [result for result in results if result is not None]


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in kilometres."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lambda = math.radians(lon2 - lon1)
    a = math.sin(d_phi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1 - a)))


def point_in_polygon(lat: float, lon: float, ring: tuple[LatLon, ...]) -> bool:
    """Ray-casting containment test (longitude as x, latitude as y)."""
    inside = False
    for (lat1, lon1), (lat2, lon2) in zip(ring, ring[1:] + ring[:1], strict=True):
        if (lat1 > lat) != (lat2 > lat) and lon < (lon2 - lon1) * (lat - lat1) / (lat2 - lat1) + lon1:
            inside = not inside
    return inside


def _longitude_offset(lon: float, centre: float) -> float:
    return (lon - centre + 180) % 360 - 180


def distance_to_polygon_km(lat: float, lon: float, ring: tuple[LatLon, ...]) -> float:
    """Return 0 inside the polygon, else the distance to its nearest edge.

    Vertices are projected onto a local equirectangular plane centred on the point, which is
    accurate at the tens-to-hundreds of kilometres that radius filtering cares about.
    """
    # Unwrap adjacent vertices before shifting the complete ring near the query point.
    # Wrapping each vertex independently around the query splits a ring opposite it.
    unwrapped = [(ring[0][0], _longitude_offset(ring[0][1], lon))]
    for latitude, longitude in ring[1:]:
        previous = unwrapped[-1][1]
        unwrapped.append((latitude, previous + _longitude_offset(longitude, lon + previous)))
    centre = (min(x for _, x in unwrapped) + max(x for _, x in unwrapped)) / 2
    shift = 360 * round(centre / 360)
    local = tuple((latitude, longitude - shift) for latitude, longitude in unwrapped)
    if point_in_polygon(lat, 0, local):
        return 0.0
    k_lat = math.pi * EARTH_RADIUS_KM / 180.0
    k_lon = k_lat * math.cos(math.radians(lat))
    xy = [(v_lon * k_lon, (v_lat - lat) * k_lat) for v_lat, v_lon in local]
    best = math.inf
    for (x1, y1), (x2, y2) in zip(xy, xy[1:] + xy[:1], strict=True):
        dx, dy = x2 - x1, y2 - y1
        seg = dx * dx + dy * dy
        t = 0.0 if seg == 0 else max(0.0, min(1.0, -(x1 * dx + y1 * dy) / seg))
        best = min(best, math.hypot(x1 + t * dx, y1 + t * dy))
    return 0.0 if best <= 0.001 else best


def source_geometry(areas: tuple[CapArea, ...]) -> SourceGeometry | None:
    """Keep CAP polygons and true circles without approximating the warning area."""
    polygons = tuple(ring for area in areas for ring in area.polygons)
    circles = tuple(circle for area in areas for circle in area.circles)
    return SourceGeometry(polygons=polygons, circles=circles) if polygons or circles else None


def source_spatial_state(lat: float, lon: float, geometry: SourceGeometry) -> tuple[float | None, bool | None]:
    """Measure proximity to all source shapes and containment in areal shapes."""
    area_distances = [distance_to_polygon_km(lat, lon, ring) for ring in geometry.polygons]
    point_distances: list[float] = []
    for centre_lat, centre_lon, radius in geometry.circles:
        distance = max(0.0, haversine_km(lat, lon, centre_lat, centre_lon) - radius)
        (area_distances if radius > 0 else point_distances).append(distance)
    inside = 0.0 in area_distances if area_distances else None
    return min((*area_distances, *point_distances), default=None), inside


def area_distance_km(lat: float, lon: float, areas: tuple[CapArea, ...]) -> float | None:
    """Distance from a point to the union of all shapes (0 if inside any), or None without shapes."""
    distances = [distance_to_polygon_km(lat, lon, ring) for area in areas for ring in area.polygons]
    distances += [
        max(0.0, haversine_km(lat, lon, c_lat, c_lon) - radius)
        for area in areas
        for c_lat, c_lon, radius in area.circles
    ]
    return min(distances) if distances else None


def _centroid(ring: tuple[LatLon, ...]) -> LatLon:
    points = ring[:-1] if len(ring) > 3 and ring[0] == ring[-1] else ring
    return (sum(p[0] for p in points) / len(points), sum(p[1] for p in points) / len(points))


def interior_point(ring: tuple[LatLon, ...]) -> LatLon:
    """Return a point inside the polygon.

    That is the vertex mean if it is inside, else the middle of the widest horizontal span
    through the polygon (the vertex mean of a concave ring can lie outside it).
    """
    mean = _centroid(ring)
    if point_in_polygon(mean[0], mean[1], ring):
        return mean
    lats = sorted({p[0] for p in ring})
    best: tuple[float, LatLon] | None = None
    for y in [(a + b) / 2 for a, b in pairwise(lats)]:
        xs = sorted(
            lon1 + (y - lat1) * (lon2 - lon1) / (lat2 - lat1)
            for (lat1, lon1), (lat2, lon2) in zip(ring, ring[1:] + ring[:1], strict=True)
            if (lat1 > y) != (lat2 > y)
        )
        for left, right in zip(xs[::2], xs[1::2], strict=False):
            if best is None or right - left > best[0]:
                best = (right - left, (y, (left + right) / 2))
    return best[1] if best is not None else mean


def representative_point(
    areas: tuple[CapArea, ...], lat: float | None = None, lon: float | None = None
) -> LatLon | None:
    """Return a map location for the alert: a point inside the shape nearest the point, if given."""
    candidates: list[tuple[float, LatLon]] = []
    for area in areas:
        for ring in area.polygons:
            dist = distance_to_polygon_km(lat, lon, ring) if lat is not None and lon is not None else 0.0
            candidates.append((dist, interior_point(ring)))
        for c_lat, c_lon, radius in area.circles:
            dist = (
                max(0.0, haversine_km(lat, lon, c_lat, c_lon) - radius) if lat is not None and lon is not None else 0.0
            )
            candidates.append((dist, (c_lat, c_lon)))
    return min(candidates, key=lambda c: c[0])[1] if candidates else None

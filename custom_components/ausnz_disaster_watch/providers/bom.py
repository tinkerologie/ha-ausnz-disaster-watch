"""Bureau of Meteorology (BoM) weather warnings via ``api.bom.gov.au/apikey/v1`` with WMO CAP fallback.

Primary channel: BoM's coordinate-scoped JSON warnings API (``api.bom.gov.au/apikey/v1/warnings/list``),
which returns only active warnings affecting the configured location. Because these warnings carry no
polygon geometry, they are exposed as Weather Warnings, not as Located Hazards (#10).

Fallback channel: the WMO SWIC CAP RSS syndication of BoM's CAP 1.2 feed, used automatically if
``apikey/v1`` fails (including Akamai WAF HTML 404 blocks) or when no coordinates are configured.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_DOWN, Decimal
import html
import logging
import math
import re
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import defusedxml.ElementTree as ET

from custom_components.ausnz_disaster_watch.const import LAST_GOOD_MAX_AGE, STATE_ACT
from custom_components.ausnz_disaster_watch.models import (
    CanonicalHazard,
    HazardProvenance,
    HazardType,
    WarningLevel,
    WeatherWarningItem,
)
from homeassistant.util import dt as dt_util

from .base import MALFORMED_ITEM_ERRORS, BaseHazardProvider, ProviderUnavailableError, as_float, stable_id
from .cap import (
    CapAlert,
    CapDocumentCache,
    area_distance_km,
    is_current_public_alert,
    is_public_actual,
    representative_point,
    source_geometry,
    superseded_alerts,
)
from .geometry import rings_from_cap_areas, simplify_area
from .sources import DATA_SOURCES, DataSource, sources_for_provider
from .tsunami import jatwc_products

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element

_LOGGER = logging.getLogger(__name__)

BOM_API_BASE_URL = "https://api.bom.gov.au/apikey/v1"
BOM_WMO_FEED_URL = "https://severeweather.wmo.int/v2/cap-alerts/au-bom-en/rss.xml"
BOM_WARNINGS_PAGE = "https://www.bom.gov.au/weather-and-climate/warnings-and-alerts"
_EPOCH = datetime.min.replace(tzinfo=UTC)

_PRODUCT_RE = re.compile(r"\bID[A-Z]\d{5}\b")
_WARNING_ID_RE = re.compile(r"^ID[A-Z]\d{5}$")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MAX_DETAIL_CONCURRENCY = 5
_MAX_DETAIL_FETCHES = 20

# BoM product prefix per jurisdiction. ACT warnings are issued under the NSW prefix.
STATE_PRODUCT_PREFIXES: dict[str, tuple[str, ...]] = {
    "QLD": ("IDQ",),
    "NSW": ("IDN",),
    STATE_ACT: ("IDN",),
    "VIC": ("IDV",),
    "WA": ("IDW",),
    "SA": ("IDS",),
    "TAS": ("IDT",),
    "NT": ("IDD",),
}

_SEVERITY_LEVELS = {
    "extreme": WarningLevel.EMERGENCY_WARNING,
    "severe": WarningLevel.WATCH_AND_ACT,
    "moderate": WarningLevel.ADVICE,
    "minor": WarningLevel.ADVICE,
}


@dataclass(frozen=True, slots=True)
class _ApiWarningEntry:
    """Validated warning record parsed from ``/warnings/list``."""

    warning_id: str
    issue_raw: str
    title: str
    issued: datetime | None
    expires: datetime | None
    area_summary: str
    sub_title: str
    link: str


class BoMHazardProvider(BaseHazardProvider):
    """Provider for Bureau of Meteorology (BoM) weather warnings."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Initialise the provider with a CAP document cache that persists across polls."""
        super().__init__(*args, **kwargs)
        self._cap_documents = CapDocumentCache("BoM CAP document")
        # Cached active area_summary per (warning_id, issue_datetime_utc) for apikey/v1 detail fetches
        self._detail_areas: dict[tuple[str, str], str | None] = {}
        # Unlocated warnings from the last successful poll, with each alert's expiry
        self._weather_warnings: list[tuple[datetime | None, WeatherWarningItem]] = []
        self._weather_warnings_at: datetime | None = None
        # Register key of the channel that served the latest successful poll ("bom_api" or "bom_wmo")
        self._last_source: str | None = None

    @property
    def data_sources(self) -> tuple[DataSource, ...]:
        """Return the active BoM channel from the latest poll, or both channels before first poll."""
        if self._last_source is not None and self._last_source in DATA_SOURCES:
            return (DATA_SOURCES[self._last_source],)
        return sources_for_provider(type(self).__name__)

    @property
    def state_code(self) -> str:
        """Return state code from config or national."""
        return str(self.config.get("state", "ALL")).upper()

    async def async_fetch_hazards(self) -> list[CanonicalHazard]:
        """Fetch current BoM warnings via ``apikey/v1``, falling back to WMO CAP RSS."""
        coords = self._valid_coordinates()
        if coords is not None and self.state_code != "ALL":
            try:
                await self._async_fetch_apikey_warnings(*coords)
            except ProviderUnavailableError as err:
                _LOGGER.debug("BoM apikey/v1 warnings unavailable, falling back to WMO CAP: %s", err)
            else:
                return []
        return await self._async_fetch_wmo_cap()

    def _valid_coordinates(self) -> tuple[float, float] | None:
        """Return ``(lat, lon)`` when configured coordinates are valid WGS84 numbers."""
        lat, lon = as_float(self.config.get("latitude")), as_float(self.config.get("longitude"))
        if (
            lat is None
            or lon is None
            or not (math.isfinite(lat) and math.isfinite(lon))
            or not (-90.0 <= lat <= 90.0)
            or not (-180.0 <= lon <= 180.0)
        ):
            return None
        return lat, lon

    async def _async_fetch_apikey_warnings(self, lat: float, lon: float) -> None:
        """Fetch coordinate-scoped Weather Warnings from ``api.bom.gov.au/apikey/v1``."""
        area_code = _warning_area_code(lat, lon)
        url = f"{BOM_API_BASE_URL}/warnings/list?area_type=coordinate&area_code={area_code}"
        payload = self.require_dict(
            await self.async_fetch_feed_json(url, "BoM warnings API", headers={"Accept": "application/json"}),
            "BoM warnings API",
        )
        raw_warnings = self.require_list(payload, "warnings", "BoM warnings API")
        now = dt_util.utcnow()
        active_entries: list[_ApiWarningEntry] = []
        for entry in raw_warnings:
            if not isinstance(entry, Mapping) or _is_cancelled_warning(entry):
                continue
            title = _clean_text(entry.get("title"))
            if not title:
                continue
            issue_raw = _clean_text(entry.get("issue_datetime_utc"))
            issued = self.parse_datetime(issue_raw)
            expires = self.parse_datetime(_clean_text(entry.get("expires_datetime_utc")))
            if expires is not None and expires <= now:
                continue
            active_entries.append(
                _ApiWarningEntry(
                    warning_id=_clean_text(entry.get("id")),
                    issue_raw=issue_raw,
                    title=title,
                    issued=issued,
                    expires=expires,
                    area_summary=_clean_text(entry.get("area_summary")),
                    sub_title=_clean_text(entry.get("sub_title")),
                    link=_bom_link(entry.get("link_details")),
                )
            )

        detail_keys = {
            (item.warning_id, item.issue_raw)
            for item in active_entries
            if not item.area_summary and _WARNING_ID_RE.fullmatch(item.warning_id)
        }
        self._detail_areas = {key: value for key, value in self._detail_areas.items() if key in detail_keys}
        missing = sorted(key for key in detail_keys if key not in self._detail_areas)[:_MAX_DETAIL_FETCHES]
        if missing:
            await self._async_fetch_detail_areas(missing)

        weather_warnings: list[tuple[datetime | None, WeatherWarningItem]] = []
        for item in active_entries:
            detail_area = self._detail_areas.get((item.warning_id, item.issue_raw)) if not item.area_summary else None
            locations = item.area_summary or detail_area or item.sub_title or None
            weather_warnings.append(
                (
                    item.expires,
                    WeatherWarningItem(
                        title=item.title,
                        link=item.link,
                        locations=locations,
                        pub_date=item.issued,
                    ),
                )
            )
        self._weather_warnings = weather_warnings
        self._weather_warnings_at = now
        self._last_source = "bom_api"

    async def _async_fetch_detail_areas(self, keys: list[tuple[str, str]]) -> None:
        """Fetch and cache active area summaries from ``/warnings/warning/{id}``."""
        semaphore = asyncio.Semaphore(_MAX_DETAIL_CONCURRENCY)

        async def _fetch_one(key: tuple[str, str]) -> tuple[tuple[str, str], str | None] | None:
            warning_id, _ = key
            url = f"{BOM_API_BASE_URL}/warnings/warning/{warning_id}"
            async with semaphore:
                try:
                    payload = await self.async_fetch_feed_json(
                        url, "BoM warning detail API", headers={"Accept": "application/json"}
                    )
                except ProviderUnavailableError as err:
                    _LOGGER.debug("BoM warning detail %s unavailable: %s", warning_id, err)
                    return None
            if not isinstance(payload, Mapping) or not isinstance(warning := payload.get("warning"), Mapping):
                _LOGGER.debug("BoM warning detail %s returned unexpected payload shape", warning_id)
                return None
            return key, _extract_detail_areas(warning)

        results = await asyncio.gather(*(_fetch_one(key) for key in keys))
        for result in results:
            if result is not None:
                key, areas = result
                self._detail_areas[key] = areas

    async def _async_fetch_wmo_cap(self) -> list[CanonicalHazard]:
        """Fetch current BoM warnings via the WMO SWIC CAP RSS feed."""
        xml_text = await self.async_fetch_feed_text(BOM_WMO_FEED_URL, "BoM CAP feed")
        try:
            root = ET.fromstring(xml_text)
        except (ET.ParseError, ValueError) as err:
            raise ProviderUnavailableError(f"BoM CAP feed returned invalid XML: {err}") from err
        channel = root.find("channel")
        if channel is None:
            raise ProviderUnavailableError("BoM CAP feed has no channel")

        items = channel.findall("item")
        self._cap_documents.prune({(item.findtext("guid") or "").strip() for item in items})
        candidates = self._candidate_items_per_product(items)
        alerts = _newest_message_per_product(await self._async_load_alerts(candidates))
        now = dt_util.utcnow()

        hazards: list[CanonicalHazard] = []
        weather_warnings: list[tuple[datetime | None, WeatherWarningItem]] = []
        for product_id, item, alert in alerts:
            try:
                if not is_current_public_alert(alert, now):
                    continue
                hazard = self._build_hazard(product_id, item, alert)
                if hazard is not None:
                    hazards.append(hazard)
                else:
                    weather_warnings.append((alert.expires, self._build_weather_warning(item, alert)))
            except MALFORMED_ITEM_ERRORS as err:
                _LOGGER.debug("Skipping malformed BoM item %s: %s", product_id, err)
        self._weather_warnings = weather_warnings
        self._weather_warnings_at = now
        self._last_source = "bom_wmo"
        return hazards

    async def async_fetch_weather_warnings(self) -> list[WeatherWarningItem]:
        """Return current BoM warnings that have no area geometry (from the latest hazard poll).

        While the feed is failing, the last good list is kept for ``LAST_GOOD_MAX_AGE`` like
        hazards are, and warnings that have since expired are dropped.
        """
        now = dt_util.utcnow()
        if self._weather_warnings_at is None or now - self._weather_warnings_at > LAST_GOOD_MAX_AGE:
            return []
        return [item for expires, item in self._weather_warnings if expires is None or expires > now]

    def _accepts_product(self, product_id: str | None) -> bool:
        """Return True if the product belongs to the configured jurisdiction.

        JATWC tsunami products are national (``IDY68...``): the national ones and the state's
        own bulletin are accepted for every state (#37).
        """
        prefixes = STATE_PRODUCT_PREFIXES.get(self.state_code)
        if prefixes is None or product_id is None:
            return True  # "ALL"/unknown state, or an item without a product id
        return product_id.startswith(prefixes) or product_id in jatwc_products(self.state_code)

    def _candidate_items_per_product(self, items: list[Element]) -> list[tuple[str, Element]]:
        """Group items by BoM product and keep the newest by RSS pubDate.

        Items that tie on the newest pubDate, or whose pubDate cannot be parsed, are all kept so
        the CAP lifecycle (``sent`` and ``references``) can decide between them.
        """
        groups: dict[str, list[tuple[datetime | None, Element]]] = {}
        for item in items:
            guid = (item.findtext("guid") or "").strip()
            title = (item.findtext("title") or "").strip()
            match = _PRODUCT_RE.search(f"{guid} {item.findtext('link') or ''} {title}")
            product_id = match.group(0) if match else None
            if not self._accepts_product(product_id):
                continue
            key = product_id or stable_id("BOM", guid or title)
            groups.setdefault(key, []).append((self.parse_datetime(item.findtext("pubDate")), item))
        candidates: list[tuple[str, Element]] = []
        for key, group in groups.items():
            newest = max((published for published, _ in group if published is not None), default=None)
            candidates.extend((key, item) for published, item in group if published in (None, newest))
        return candidates

    async def _async_load_alerts(self, candidates: list[tuple[str, Element]]) -> list[tuple[str, Element, CapAlert]]:
        """Fetch (or reuse cached) CAP documents for each product's candidate items."""
        entries = [
            ((product_id, item), (item.findtext("guid") or "").strip(), (item.findtext("link") or "").strip())
            for product_id, item in candidates
        ]
        loaded = await self._cap_documents.async_load(
            lambda url: self.async_fetch_feed_text(url, "BoM CAP document"), entries
        )
        return [(product_id, item, alert) for (product_id, item), alert in loaded]

    def _build_hazard(self, product_id: str, item: Element, alert: CapAlert) -> CanonicalHazard | None:
        """Return a located hazard, or None if the alert has no area geometry."""
        if not alert.has_geometry:
            return None
        lat, lon = as_float(self.config.get("latitude")), as_float(self.config.get("longitude"))
        location = representative_point(alert.areas, lat, lon)
        if location is None:  # pragma: no cover - has_geometry guarantees a shape
            return None
        title = (item.findtext("title") or alert.headline or alert.event).strip()
        return CanonicalHazard(
            id=f"BOM_{product_id}",
            source="Bureau of Meteorology",
            title=title,
            hazard_type=HazardType.from_str(f"{title} {alert.event}"),
            warning_level=_warning_level(title, alert),
            latitude=location[0],
            longitude=location[1],
            updated_at=alert.sent,
            location_name=alert.area_description[:120] or "Australia",
            distance_km=area_distance_km(lat, lon, alert.areas) if lat is not None and lon is not None else None,
            area=simplify_area(rings_from_cap_areas(alert.areas)),
            source_geometry=source_geometry(alert.areas),
            provenance=HazardProvenance.ISSUED_WARNING,
            native_warning_level=alert.parameter("ColourCode") or alert.severity or None,
            responsible_agency="Bureau of Meteorology",
            web_url=_web_url(item, alert),
            expires=alert.expires,
            call_to_action=alert.instruction or None,
            raw_properties={
                "product_id": product_id,
                "cap_identifier": alert.identifier,
                "msg_type": alert.msg_type,
                "severity": alert.severity,
                "urgency": alert.urgency,
                "event": alert.event,
                "onset": alert.onset.isoformat() if alert.onset else None,
                "expires": alert.expires.isoformat() if alert.expires else None,
            },
        )

    def _build_weather_warning(self, item: Element, alert: CapAlert) -> WeatherWarningItem:
        """Return the summary entry for an alert without area geometry."""
        return WeatherWarningItem(
            title=(item.findtext("title") or alert.headline or alert.event).strip(),
            link=_web_url(item, alert),
            locations=alert.area_description or None,
            pub_date=alert.sent,
        )


def _newest_message_per_product(
    alerts: list[tuple[str, Element, CapAlert]],
) -> list[tuple[str, Element, CapAlert]]:
    """Keep one CAP message per product: never one a sibling updates or cancels, else the latest sent."""
    groups: dict[str, list[tuple[str, Element, CapAlert]]] = {}
    for entry in alerts:
        groups.setdefault(entry[0], []).append(entry)
    result: list[tuple[str, Element, CapAlert]] = []
    for group in groups.values():
        referenced = superseded_alerts(alert for _, _, alert in group)
        candidates = [
            entry
            for entry in group
            if is_public_actual(entry[2]) and entry[2].msg_type.casefold() in ("", "alert", "update", "cancel")
        ]
        live = [entry for entry in candidates if (entry[2].sender, entry[2].identifier) not in referenced] or candidates
        if live:
            result.append(max(live, key=lambda entry: (entry[2].sent or _EPOCH, entry[2].identifier)))
    return result


def _warning_level(title: str, alert: CapAlert) -> WarningLevel:
    """Australian Warning System level from the title, else from CAP severity."""
    level = WarningLevel.from_str(title)
    if level is WarningLevel.UNKNOWN:
        level = _SEVERITY_LEVELS.get(alert.severity.lower(), WarningLevel.ADVICE)
    return level


def _validated_bom_url(raw: Any) -> str | None:
    """Return an HTTPS ``www.bom.gov.au`` URL when valid and credential-free, else None."""
    if not isinstance(raw, str):
        return None
    candidate = raw.strip()
    try:
        parts = urlsplit(candidate)
    except ValueError:
        return None
    if (
        parts.scheme in ("http", "https")
        and (parts.hostname or "").lower() == "www.bom.gov.au"
        and parts.username is None
        and parts.password is None
    ):
        return parts._replace(scheme="https").geturl() if parts.scheme == "http" else candidate
    return None


def _bom_link(raw: Any) -> str:
    """Return a validated ``www.bom.gov.au`` HTTPS URL, else the canonical BoM warnings page."""
    return _validated_bom_url(raw) or BOM_WARNINGS_PAGE


def _web_url(item: Element, alert: CapAlert) -> str:
    """Prefer BoM's own warning page from the CAP document, then the RSS link."""
    if bom_url := _validated_bom_url(alert.web):
        return bom_url
    return (item.findtext("link") or "").strip() or BOM_WARNINGS_PAGE


def _warning_area_code(lat: float, lon: float) -> str:
    """Format ``lon,lat`` truncated toward zero to two decimal places for ``apikey/v1``."""
    lon_q = Decimal(str(lon)).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    lat_q = Decimal(str(lat)).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    return f"{lon_q},{lat_q}"


def _is_cancelled_warning(entry: Mapping[str, Any]) -> bool:
    """Return True if an ``apikey/v1`` warning entry is cancelled for the queried coordinate."""
    issue_type = _clean_text(entry.get("issue_type")).lower()
    if issue_type.startswith("cancel"):
        return True
    raw_severities = entry.get("severity_code")
    if isinstance(raw_severities, list):
        codes = [code.upper() for item in raw_severities if (code := _clean_text(item))]
        if codes and all(code == "CAN" for code in codes):
            return True
    return False


def _is_cancelled_info(section: Mapping[str, Any]) -> bool:
    """Return True if a warning detail ``info`` section represents a cancellation."""
    phase = _clean_text(section.get("phase")).upper()
    if phase.startswith("CAN"):
        return True
    return _clean_text(section.get("severity_code")).upper() == "CAN"


def _extract_detail_areas(warning: Mapping[str, Any]) -> str | None:
    """Return active ``info[].area_summary`` strings joined cleanly, or None."""
    raw_info = warning.get("info")
    if not isinstance(raw_info, list):
        return None
    areas: dict[str, None] = {}
    for section in raw_info:
        if not isinstance(section, Mapping) or _is_cancelled_info(section):
            continue
        if area := _clean_text(section.get("area_summary")):
            areas[area] = None
    return "; ".join(areas) or None


def _clean_text(value: Any) -> str:
    """Return plain text with HTML tags stripped and whitespace collapsed, or empty string."""
    if not isinstance(value, str):
        return ""
    stripped = html.unescape(_HTML_TAG_RE.sub(" ", value))
    return " ".join(stripped.split())

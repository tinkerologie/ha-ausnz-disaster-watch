"""BoM provider (#10): CAP lifecycle, product grouping, area geometry and the CAP helpers."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import defusedxml.ElementTree as ET
import pytest

from custom_components.ausnz_disaster_watch.models import HazardType, WarningLevel
from custom_components.ausnz_disaster_watch.providers.base import ProviderUnavailableError
from custom_components.ausnz_disaster_watch.providers.bom import (
    BOM_API_BASE_URL,
    BOM_WARNINGS_PAGE,
    BOM_WMO_FEED_URL,
    BoMHazardProvider,
    _web_url,
)
from custom_components.ausnz_disaster_watch.providers.cap import (
    CapArea,
    area_distance_km,
    distance_to_polygon_km,
    haversine_km,
    parse_cap,
    point_in_polygon,
    representative_point,
)
from homeassistant.core import HomeAssistant

NOW = datetime(2026, 10, 15, 10, 0, tzinfo=UTC)
HOME = {"latitude": -27.47, "longitude": 153.02}  # Brisbane
# Square around Brisbane, and one ~200 km west near Dalby (CAP order is lat,lon)
BRISBANE_POLY = "-27.3,152.9 -27.3,153.2 -27.6,153.2 -27.6,152.9 -27.3,152.9"
WEST_POLY = "-27.0,150.9 -27.0,151.3 -27.4,151.3 -27.4,150.9 -27.0,150.9"


def cap(
    identifier: str,
    *,
    msg_type: str = "Alert",
    status: str = "Actual",
    sent: str = "2026-10-15T09:00:00+00:00",
    expires: str = "2026-10-15T12:00:00+00:00",
    severity: str = "Severe",
    event: str = "Thunderstorm",
    polygon: str | None = None,
    circle: str | None = None,
    references: str = "",
    geocode: str = "QLD_PW015",
) -> str:
    """Build a CAP 1.2 document."""
    shapes = (f"<polygon>{polygon}</polygon>" if polygon else "") + (f"<circle>{circle}</circle>" if circle else "")
    refs = f"<references>{references}</references>" if references else ""
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<alert xmlns="urn:oasis:names:tc:emergency:cap:1.2">
  <identifier>{identifier}</identifier><sender>CAP.Message@bom.gov.au</sender><sent>{sent}</sent>
  <status>{status}</status><msgType>{msg_type}</msgType><scope>Public</scope>{refs}
  <info><language>en-AU</language><event>{event}</event><urgency>Expected</urgency><severity>{severity}</severity>
    <expires>{expires}</expires><headline>{event} warning</headline><web>http://www.bom.gov.au/qld/warnings/</web>
    <area><areaDesc>Queensland: Southeast Coast</areaDesc>{shapes}
      <geocode><valueName>AMOC-AreaCode</valueName><value>{geocode}</value></geocode></area>
  </info>
</alert>"""


def rss(*items: tuple[str, str, str, str]) -> str:
    """Build the WMO RSS feed from (guid, title, link, pubDate) tuples."""
    body = "".join(
        f"<item><title>{title}</title><link>{link}</link><guid>{guid}</guid><pubDate>{pub}</pubDate></item>"
        for guid, title, link, pub in items
    )
    return f"<rss version='2.0'><channel><title>BoM</title>{body}</channel></rss>"


def make_provider(
    hass: HomeAssistant,
    documents: dict[str, str],
    state: str = "QLD",
    *,
    json_documents: dict[str, object] | None = None,
    location: dict[str, float] | None = None,
) -> tuple[BoMHazardProvider, MagicMock]:
    """Provider whose text and JSON fetches are routed to fixtures (missing URL -> network error)."""
    coords = HOME if location is None else location
    provider = BoMHazardProvider(hass, MagicMock(), {"state": state, **coords})

    async def fetch_text(url: str, headers: dict[str, str] | None = None) -> str:
        if url not in documents:
            raise aiohttp.ClientError(f"no route for {url}")
        return documents[url]

    async def fetch_json(url: str, headers: dict[str, str] | None = None) -> object:
        if json_documents is None or url not in json_documents:
            raise aiohttp.ClientError(f"no json route for {url}")
        value = json_documents[url]
        if isinstance(value, Exception):
            raise value
        return value

    provider.async_fetch_text = AsyncMock(side_effect=fetch_text)
    provider.async_fetch_json = AsyncMock(side_effect=fetch_json)
    return provider, provider.async_fetch_text


@pytest.fixture(autouse=True)
def fixed_now():
    """Freeze the provider's clock."""
    with patch("custom_components.ausnz_disaster_watch.providers.bom.dt_util.utcnow", return_value=NOW):
        yield


async def test_lifecycle_newest_message_per_product(hass: HomeAssistant) -> None:
    """Only the newest message per product counts: updates replace, cancellations remove, expired drop."""
    feed = rss(
        ("AusBoM-IDQ21033-1", "Severe Thunderstorm Warning (old)", "https://cap/1", "Thu, 15 Oct 2026 08:00:00 +0000"),
        ("AusBoM-IDQ21033-2", "Severe Thunderstorm Warning", "https://cap/2", "Thu, 15 Oct 2026 09:00:00 +0000"),
        ("AusBoM-IDQ20085-1", "Strong Wind Warning", "https://cap/3", "Thu, 15 Oct 2026 08:00:00 +0000"),
        (
            "AusBoM-IDQ20085-2",
            "Cancellation of Strong Wind Warning",
            "https://cap/4",
            "Thu, 15 Oct 2026 09:30:00 +0000",
        ),
        ("AusBoM-IDQ10090-1", "Fire Weather Warning", "https://cap/5", "Thu, 15 Oct 2026 01:00:00 +0000"),
        ("AusBoM-IDQ99999-1", "Exercise Warning", "https://cap/6", "Thu, 15 Oct 2026 09:00:00 +0000"),
    )
    provider, fetch = make_provider(
        hass,
        {
            BOM_WMO_FEED_URL: feed,
            "https://cap/1": cap("AusBoM-IDQ21033-1", polygon=BRISBANE_POLY),
            "https://cap/2": cap(
                "AusBoM-IDQ21033-2",
                msg_type="Update",
                polygon=BRISBANE_POLY,
                references="CAP.Message@bom.gov.au,AusBoM-IDQ21033-1,x",
            ),
            "https://cap/3": cap("AusBoM-IDQ20085-1", polygon=BRISBANE_POLY),
            "https://cap/4": cap("AusBoM-IDQ20085-2", msg_type="Cancel", polygon=BRISBANE_POLY),
            "https://cap/5": cap("AusBoM-IDQ10090-1", expires="2026-10-15T06:00:00+00:00", polygon=BRISBANE_POLY),
            "https://cap/6": cap("AusBoM-IDQ99999-1", status="Exercise", polygon=BRISBANE_POLY),
        },
    )
    hazards = await provider.async_fetch_hazards()

    assert [h.id for h in hazards] == ["BOM_IDQ21033"]
    hazard = hazards[0]
    assert hazard.title == "Severe Thunderstorm Warning"
    assert hazard.raw_properties["cap_identifier"] == "AusBoM-IDQ21033-2"
    assert hazard.hazard_type is HazardType.SEVERE_STORM
    assert hazard.warning_level is WarningLevel.WATCH_AND_ACT  # from CAP severity "Severe"
    assert hazard.updated_at == datetime(2026, 10, 15, 9, 0, tzinfo=UTC)
    assert hazard.web_url == "https://www.bom.gov.au/qld/warnings/"
    # Older messages of the same product are never fetched
    assert "https://cap/1" not in [call.args[0] for call in fetch.await_args_list]


async def test_area_geometry_drives_location_and_distance(hass: HomeAssistant) -> None:
    """Home inside the polygon: distance 0, located at the area centre (never at home)."""
    feed = rss(
        ("AusBoM-IDQ21033-1", "Severe Thunderstorm Warning", "https://cap/in", "Thu, 15 Oct 2026 09:00:00 +0000"),
        ("AusBoM-IDQ21034-1", "Severe Thunderstorm Warning", "https://cap/far", "Thu, 15 Oct 2026 09:00:00 +0000"),
        ("AusBoM-IDQ21035-1", "Flood Watch", "https://cap/circle", "Thu, 15 Oct 2026 09:00:00 +0000"),
    )
    provider, _ = make_provider(
        hass,
        {
            BOM_WMO_FEED_URL: feed,
            "https://cap/in": cap("in", polygon=BRISBANE_POLY),
            "https://cap/far": cap("far", polygon=WEST_POLY),
            "https://cap/circle": cap("circle", event="Flood", circle="-27.47,153.02 5"),
        },
    )
    hazards = {h.id: h for h in await provider.async_fetch_hazards()}

    inside = hazards["BOM_IDQ21033"]
    assert inside.distance_km == 0.0
    assert (inside.latitude, inside.longitude) == pytest.approx((-27.45, 153.05))
    assert (inside.latitude, inside.longitude) != (HOME["latitude"], HOME["longitude"])
    assert hazards["BOM_IDQ21034"].distance_km > 150
    assert hazards["BOM_IDQ21035"].distance_km == 0.0
    assert hazards["BOM_IDQ21035"].hazard_type is HazardType.FLOOD


async def test_warnings_without_geometry_are_weather_warnings(hass: HomeAssistant) -> None:
    """BoM warnings identified only by AMOC area codes are not placed on the map."""
    feed = rss(("AusBoM-IDQ21033-1", "Severe Thunderstorm Warning", "https://cap/1", "Thu, 15 Oct 2026 09:00:00 +0000"))
    provider, _ = make_provider(hass, {BOM_WMO_FEED_URL: feed, "https://cap/1": cap("AusBoM-IDQ21033-1")})

    assert await provider.async_fetch_hazards() == []
    warnings = await provider.async_fetch_weather_warnings()
    assert [(w.title, w.locations) for w in warnings] == [
        ("Severe Thunderstorm Warning", "Queensland: Southeast Coast")
    ]
    assert warnings[0].pub_date == datetime(2026, 10, 15, 9, 0, tzinfo=UTC)


async def test_state_selection_and_act(hass: HomeAssistant) -> None:
    """Other states' products are ignored; ACT accepts NSW (IDN) products."""
    feed = rss(
        ("AusBoM-IDN21001-1", "Severe Thunderstorm Warning", "https://cap/n", "Thu, 15 Oct 2026 09:00:00 +0000"),
        ("AusBoM-IDV21001-1", "Severe Thunderstorm Warning", "https://cap/v", "Thu, 15 Oct 2026 09:00:00 +0000"),
    )
    docs = {BOM_WMO_FEED_URL: feed, "https://cap/n": cap("n"), "https://cap/v": cap("v")}
    act, act_fetch = make_provider(hass, docs, state="ACT")
    await act.async_fetch_hazards()
    assert len(await act.async_fetch_weather_warnings()) == 1
    assert "https://cap/v" not in [call.args[0] for call in act_fetch.await_args_list]

    every_state, _ = make_provider(hass, docs, state="ALL")
    await every_state.async_fetch_hazards()
    assert every_state.async_fetch_json.await_count == 0
    assert len(await every_state.async_fetch_weather_warnings()) == 2


async def test_cap_cache_and_fetch_failures(hass: HomeAssistant) -> None:
    """CAP alerts are fetched once; failed downloads and non-CAP responses are retried next poll."""
    feed = rss(
        ("AusBoM-IDQ21033-1", "Severe Thunderstorm Warning", "https://cap/1", "Thu, 15 Oct 2026 09:00:00 +0000"),
        ("AusBoM-IDQ21034-1", "Severe Thunderstorm Warning", "https://cap/down", "Thu, 15 Oct 2026 09:00:00 +0000"),
        ("AusBoM-IDQ21035-1", "Severe Thunderstorm Warning", "https://cap/junk", "Thu, 15 Oct 2026 09:00:00 +0000"),
        ("no-product-no-link", "Marine Wind Warning", "", "Thu, 15 Oct 2026 09:00:00 +0000"),
    )
    docs = {BOM_WMO_FEED_URL: feed, "https://cap/1": cap("one", polygon=BRISBANE_POLY), "https://cap/junk": "<not cap"}
    provider, fetch = make_provider(hass, docs)

    # A document that cannot be downloaded, or is not CAP (an HTTP 200 error page), makes the
    # poll incomplete, not an all-clear
    for _ in range(2):
        with pytest.raises(ProviderUnavailableError, match="2 BoM CAP document"):
            await provider.async_fetch_hazards()
    urls = [call.args[0] for call in fetch.await_args_list]
    assert urls.count("https://cap/1") == 1  # cached
    assert urls.count("https://cap/junk") == 2  # non-CAP response retried, never cached
    assert urls.count("https://cap/down") == 2  # network failure retried

    # Once the endpoints recover, the warnings appear
    docs["https://cap/down"] = cap("down")
    docs["https://cap/junk"] = cap("junk", polygon=BRISBANE_POLY)
    assert sorted(h.id for h in await provider.async_fetch_hazards()) == ["BOM_IDQ21033", "BOM_IDQ21035"]

    # Items that leave the feed are forgotten
    docs[BOM_WMO_FEED_URL] = rss()
    await provider.async_fetch_hazards()
    assert len(provider._cap_documents) == 0


async def test_feed_level_failures(hass: HomeAssistant) -> None:
    """Unreachable feed, invalid XML or no channel make the provider unavailable."""
    provider, _ = make_provider(hass, {})
    with pytest.raises(ProviderUnavailableError):
        await provider.async_fetch_hazards()
    for body in ("<rss><channel>", "<rss></rss>"):
        provider, _ = make_provider(hass, {BOM_WMO_FEED_URL: body})
        with pytest.raises(ProviderUnavailableError):
            await provider.async_fetch_hazards()


async def test_titles_levels_and_unlocated_config(hass: HomeAssistant) -> None:
    """Title-derived AWS level wins; without a configured location the distance is left to the coordinator."""
    feed = rss(
        ("AusBoM-IDQ21033-1", "Emergency Warning: Tropical Cyclone", "https://cap/1", "Thu, 15 Oct 2026 09:00:00 +0000")
    )
    provider, _ = make_provider(
        hass,
        {BOM_WMO_FEED_URL: feed, "https://cap/1": cap("x", severity="Minor", event="Cyclone", polygon=BRISBANE_POLY)},
    )
    provider.config.pop("latitude")
    hazard = (await provider.async_fetch_hazards())[0]
    assert hazard.warning_level is WarningLevel.EMERGENCY_WARNING
    assert hazard.hazard_type is HazardType.CYCLONE
    assert hazard.distance_km is None

    # Unknown CAP severity falls back to Advice; a malformed item is skipped
    provider, _ = make_provider(
        hass, {BOM_WMO_FEED_URL: feed, "https://cap/1": cap("x", severity="Unknown", polygon=BRISBANE_POLY)}
    )
    assert (await provider.async_fetch_hazards())[0].warning_level is WarningLevel.EMERGENCY_WARNING
    feed2 = rss(("AusBoM-IDQ21033-1", "Thunderstorm", "https://cap/1", "Thu, 15 Oct 2026 09:00:00 +0000"))
    provider, _ = make_provider(
        hass, {BOM_WMO_FEED_URL: feed2, "https://cap/1": cap("x", severity="Unknown", polygon=BRISBANE_POLY)}
    )
    assert (await provider.async_fetch_hazards())[0].warning_level is WarningLevel.ADVICE
    with patch.object(provider, "_build_hazard", side_effect=ValueError("bad")):
        assert await provider.async_fetch_hazards() == []


def test_parse_cap_fields_and_malformed_input() -> None:
    """parse_cap reads lifecycle, info and areas; tolerates bad coordinates; rejects non-CAP."""
    alert = parse_cap(
        cap(
            "AusBoM-IDQ21033-2",
            msg_type="Update",
            references="CAP.Message@bom.gov.au,AusBoM-IDQ21033-1,2026-10-15T06:00:00+00:00 junk",
            polygon="-27.3,152.9 bad -27.3,153.2 -27.6,153.2 99,0",
            circle="-27.47,153.02 5",
        )
    )
    assert alert is not None
    assert alert.msg_type == "Update"
    assert alert.references == ("AusBoM-IDQ21033-1",)
    assert alert.expires == datetime(2026, 10, 15, 12, 0, tzinfo=UTC)
    assert alert.area_description == "Queensland: Southeast Coast"
    assert alert.areas[0].polygons == (((-27.3, 152.9), (-27.3, 153.2), (-27.6, 153.2)),)
    assert alert.areas[0].circles == ((-27.47, 153.02, 5.0),)
    assert alert.areas[0].geocodes == (("AMOC-AreaCode", "QLD_PW015"),)
    assert alert.has_geometry

    assert parse_cap("<oops") is None
    assert parse_cap("<rss/>") is None
    # A two-point "polygon" and malformed circles are ignored
    sparse = parse_cap(cap("x", polygon="-27,153 -28,153", circle="nonsense"))
    assert sparse is not None and not sparse.has_geometry
    assert parse_cap(cap("x", circle="-27,153 -1")).areas[0].circles == ()  # type: ignore[union-attr]
    # Wrapped alerts (e.g. EDXL) are found too
    wrapped = parse_cap(f"<edxl>{cap('w').split('?>', 1)[1]}</edxl>")
    assert wrapped is not None and wrapped.identifier == "w"


def test_area_geometry_helpers() -> None:
    """Containment, edge distance, circle distance, union semantics and representative point."""
    ring = ((-27.3, 152.9), (-27.3, 153.2), (-27.6, 153.2), (-27.6, 152.9), (-27.3, 152.9))
    assert point_in_polygon(-27.47, 153.02, ring)
    assert not point_in_polygon(-27.0, 153.02, ring)
    assert distance_to_polygon_km(-27.47, 153.02, ring) == 0.0
    # 0.3 degrees of latitude north of the top edge is ~33 km
    assert distance_to_polygon_km(-27.0, 153.05, ring) == pytest.approx(33.4, abs=0.5)
    assert haversine_km(-27.47, 153.02, -27.47, 153.02) == 0.0

    near_circle = CapArea("c", (), ((-27.47, 153.30, 10.0),), ())
    far_poly = CapArea("p", (ring,), (), ())
    # Union: inside the polygon wins over the circle
    assert area_distance_km(-27.47, 153.02, (near_circle, far_poly)) == 0.0
    assert area_distance_km(-27.47, 153.02, (near_circle,)) == pytest.approx(17.7, abs=0.5)
    assert area_distance_km(-27.47, 153.02, (CapArea("none", (), (), ()),)) is None

    assert representative_point((far_poly, near_circle), -27.47, 153.02) == pytest.approx((-27.45, 153.05))
    assert representative_point((near_circle,)) == (-27.47, 153.30)
    assert representative_point(()) is None


async def test_link_fallbacks_and_bad_config(hass: HomeAssistant) -> None:
    """Non-BoM CAP web pages fall back to the RSS link, then the BoM warnings page; bad coordinates are ignored."""
    no_web = cap("x", polygon=BRISBANE_POLY).replace(
        "<web>http://www.bom.gov.au/qld/warnings/</web>", "<web>https://example.org</web>"
    )
    feed = rss(("AusBoM-IDQ21033-1", "Severe Thunderstorm Warning", "https://cap/1", "Thu, 15 Oct 2026 09:00:00 +0000"))
    provider, _ = make_provider(hass, {BOM_WMO_FEED_URL: feed, "https://cap/1": no_web})
    provider.config["latitude"] = "not-a-number"
    hazard = (await provider.async_fetch_hazards())[0]
    assert hazard.web_url == "https://cap/1"
    assert hazard.distance_km is None  # invalid configured latitude: coordinator computes distance

    item_without_link = ET.fromstring("<item><title>t</title></item>")
    assert _web_url(item_without_link, parse_cap(no_web)) == BOM_WARNINGS_PAGE  # type: ignore[arg-type]


def test_parse_cap_without_info() -> None:
    """An alert without <info> still parses (no areas, empty info fields)."""
    alert = parse_cap(
        '<alert xmlns="urn:oasis:names:tc:emergency:cap:1.2"><identifier>i</identifier>'
        "<status>Actual</status><msgType>Alert</msgType></alert>"
    )
    assert alert is not None
    assert alert.areas == ()
    assert alert.event == "" and alert.expires is None


async def test_lifecycle_ties_use_cap_sent_and_references(hass: HomeAssistant) -> None:
    """When RSS dates tie or cannot be parsed, CAP references and sent decide, whatever the feed order."""
    same = "Thu, 15 Oct 2026 09:00:00 +0000"
    docs = {
        "https://cap/a1": cap("A1", sent="2026-10-15T08:00:00+00:00", polygon=BRISBANE_POLY),
        "https://cap/a2": cap(
            "A2", msg_type="Cancel", sent="2026-10-15T08:00:00+00:00", references="CAP.Message@bom.gov.au,A1,x"
        ),
        "https://cap/b1": cap("B1", sent="2026-10-15T08:00:00+00:00", polygon=BRISBANE_POLY),
        "https://cap/b2": cap("B2", msg_type="Update", sent="2026-10-15T08:30:00+00:00", polygon=BRISBANE_POLY),
    }
    items = [
        # Cancellation listed first, tying pubDate: the referenced alert must not resurface
        ("AusBoM-IDQ21033-2", "Cancellation", "https://cap/a2", same),
        ("AusBoM-IDQ21033-1", "Severe Thunderstorm Warning", "https://cap/a1", same),
        # Unparsable pubDates: the later CAP sent wins
        ("AusBoM-IDQ21034-2", "Severe Thunderstorm Warning (update)", "https://cap/b2", "not a date"),
        ("AusBoM-IDQ21034-1", "Severe Thunderstorm Warning", "https://cap/b1", "not a date"),
    ]
    for order in (items, items[::-1]):
        provider, _ = make_provider(hass, {BOM_WMO_FEED_URL: rss(*order), **docs})
        hazards = await provider.async_fetch_hazards()
        assert [(h.id, h.raw_properties["cap_identifier"]) for h in hazards] == [("BOM_IDQ21034", "B2")]


async def test_weather_warnings_survive_short_outages_only(hass: HomeAssistant) -> None:
    """During a feed outage the last warnings are kept until they expire or become too old."""
    feed = rss(
        ("AusBoM-IDQ21033-1", "Severe Thunderstorm Warning", "https://cap/1", "Thu, 15 Oct 2026 09:00:00 +0000"),
        ("AusBoM-IDQ20085-1", "Strong Wind Warning", "https://cap/2", "Thu, 15 Oct 2026 09:00:00 +0000"),
    )
    docs = {
        BOM_WMO_FEED_URL: feed,
        "https://cap/1": cap("1", expires="2026-10-15T10:10:00+00:00"),
        "https://cap/2": cap("2", expires="2026-10-15T18:00:00+00:00"),
    }
    provider, _ = make_provider(hass, docs)
    assert await provider.async_fetch_weather_warnings() == []  # nothing polled yet
    await provider.async_fetch_hazards()
    assert len(await provider.async_fetch_weather_warnings()) == 2

    del docs[BOM_WMO_FEED_URL]
    bom_now = "custom_components.ausnz_disaster_watch.providers.bom.dt_util.utcnow"
    with patch(bom_now, return_value=datetime(2026, 10, 15, 10, 20, tzinfo=UTC)):
        with pytest.raises(ProviderUnavailableError):
            await provider.async_fetch_hazards()
        # The thunderstorm warning expired during the outage
        assert [w.title for w in await provider.async_fetch_weather_warnings()] == ["Strong Wind Warning"]
    with patch(bom_now, return_value=datetime(2026, 10, 15, 10, 31, tzinfo=UTC)):
        assert await provider.async_fetch_weather_warnings() == []


def test_representative_point_is_inside_concave_polygons() -> None:
    """The vertex mean of an L-shaped ring lies outside it; the map point must not."""
    ring = ((0.0, 0.0), (0.0, 4.0), (1.0, 4.0), (1.0, 1.0), (4.0, 1.0), (4.0, 0.0))
    point = representative_point((CapArea("L", (ring,), (), ()),))
    assert point is not None
    assert point_in_polygon(point[0], point[1], ring)
    # A degenerate ring has no interior: fall back to its vertex mean
    flat = ((0.0, 0.0), (0.0, 2.0), (0.0, 4.0))
    assert representative_point((CapArea("flat", (flat,), (), ()),)) == (0.0, 2.0)


async def test_apikey_v1_primary_warnings_and_coordinate_truncation(hass: HomeAssistant) -> None:
    """Primary apikey/v1 fetch truncates coordinates toward zero to 2 d.p. and emits WeatherWarningItems."""
    list_url = f"{BOM_API_BASE_URL}/warnings/list?area_type=coordinate&area_code=153.02,-27.46"
    provider, fetch_text = make_provider(
        hass,
        {},
        location={"latitude": -27.4698, "longitude": 153.0251},
        json_documents={
            list_url: {
                "warnings": [
                    {
                        "id": "IDQ21033",
                        "issue_datetime_utc": "2026-10-15T09:00:00Z",
                        "expires_datetime_utc": "2026-10-15T12:00:00Z",
                        "title": "Severe Thunderstorm Warning",
                        "sub_title": "Southeast Queensland",
                        "area_summary": "Brisbane and Ipswich",
                        "severity_code": ["SEV"],
                        "issue_type": "Alert",
                        "type": "WST",
                        "area_state_code": "QLD",
                        "link_details": "HTTP://www.bom.gov.au/warning/severe-thunderstorm/IDQ21033",
                    },
                    {
                        "id": "IDQ20085",
                        "issue_datetime_utc": "2026-10-15T08:30:00Z",
                        "expires_datetime_utc": "2026-10-15T14:00:00Z",
                        "title": "Strong Wind Warning",
                        "sub_title": "Queensland",
                        "area_summary": "Moreton Bay",
                        "severity_code": ["STD"],
                        "issue_type": "Update",
                        "type": "WMS",
                        "area_state_code": "QLD",
                        "link_details": "https://evil.example/phish",
                    },
                    {
                        "id": "IDQ20086",
                        "issue_datetime_utc": "2026-10-15T08:35:00Z",
                        "expires_datetime_utc": "2026-10-15T14:00:00Z",
                        "title": "Flood Warning",
                        "sub_title": "Queensland",
                        "area_summary": "Brisbane River",
                        "severity_code": ["SEV"],
                        "issue_type": "Alert",
                        "type": "WFL",
                        "area_state_code": "QLD",
                        "link_details": "http://[bad",
                    },
                ]
            }
        },
    )

    assert await provider.async_fetch_hazards() == []
    warnings = await provider.async_fetch_weather_warnings()
    assert [(w.title, w.locations, w.link, w.pub_date) for w in warnings] == [
        (
            "Severe Thunderstorm Warning",
            "Brisbane and Ipswich",
            "https://www.bom.gov.au/warning/severe-thunderstorm/IDQ21033",
            datetime(2026, 10, 15, 9, 0, tzinfo=UTC),
        ),
        (
            "Strong Wind Warning",
            "Moreton Bay",
            "https://www.bom.gov.au/weather-and-climate/warnings-and-alerts",
            datetime(2026, 10, 15, 8, 30, tzinfo=UTC),
        ),
        (
            "Flood Warning",
            "Brisbane River",
            "https://www.bom.gov.au/weather-and-climate/warnings-and-alerts",
            datetime(2026, 10, 15, 8, 35, tzinfo=UTC),
        ),
    ]
    assert BOM_WARNINGS_PAGE == "https://www.bom.gov.au/weather-and-climate/warnings-and-alerts"
    assert fetch_text.await_count == 0


async def test_apikey_v1_filters_cancelled_expired_and_strips_html(hass: HomeAssistant) -> None:
    """Cancelled (by issue_type or all-CAN severity_code) and expired warnings are dropped; HTML is stripped."""
    list_url = f"{BOM_API_BASE_URL}/warnings/list?area_type=coordinate&area_code=153.02,-27.47"
    provider, _ = make_provider(
        hass,
        {},
        json_documents={
            list_url: {
                "warnings": [
                    "not-a-dict",
                    # Blank / HTML-only title is skipped
                    {
                        "id": "IDQ20000",
                        "title": "<p>   </p>",
                        "area_summary": "Brisbane",
                        "severity_code": ["STD"],
                        "issue_type": "Alert",
                        "expires_datetime_utc": "2026-10-15T12:00:00Z",
                    },
                    # Cancelled by issue_type
                    {
                        "id": "IDQ20001",
                        "title": "Cancelled Wind Warning",
                        "area_summary": "Brisbane",
                        "severity_code": ["STD"],
                        "issue_type": "Cancellation",
                        "expires_datetime_utc": "2026-10-15T12:00:00Z",
                    },
                    # Cancelled for this coordinate via severity_code=["CAN"] even when issue_type="Alert"
                    {
                        "id": "IDQ21013",
                        "title": "Heatwave warning",
                        "sub_title": "Queensland",
                        "severity_code": ["CAN"],
                        "issue_type": "Alert",
                        "expires_datetime_utc": "2026-10-15T18:00:00Z",
                    },
                    # Expired at exact NOW or earlier
                    {
                        "id": "IDQ20002",
                        "title": "Expired Flood Watch",
                        "area_summary": "Brisbane",
                        "severity_code": ["SEV"],
                        "issue_type": "Alert",
                        "expires_datetime_utc": "2026-10-15T10:00:00Z",
                    },
                    # Mixed severity ["SEV", "CAN"] is still active; HTML tags/entities are stripped
                    {
                        "id": "IDQ21033",
                        "title": "<p>Severe Thunderstorm &amp; Hail Warning</p>",
                        "area_summary": "<b>Brisbane</b> &amp; Moreton Bay",
                        "severity_code": ["SEV", "CAN"],
                        "issue_type": "Update",
                        "issue_datetime_utc": "2026-10-15T09:15:00Z",
                        "expires_datetime_utc": "2026-10-15T12:00:00Z",
                    },
                ]
            }
        },
    )

    assert await provider.async_fetch_hazards() == []
    warnings = await provider.async_fetch_weather_warnings()
    assert [(w.title, w.locations) for w in warnings] == [
        ("Severe Thunderstorm & Hail Warning", "Brisbane & Moreton Bay")
    ]


async def test_apikey_v1_detail_enrichment_caching_and_fallback(hass: HomeAssistant) -> None:
    """Missing area_summary fetches cached active detail areas; errors fall back to sub_title."""
    list_url = f"{BOM_API_BASE_URL}/warnings/list?area_type=coordinate&area_code=153.02,-27.47"
    detail_ok = f"{BOM_API_BASE_URL}/warnings/warning/IDQ21013"
    detail_fail = f"{BOM_API_BASE_URL}/warnings/warning/IDQ20099"
    detail_bad_shape = f"{BOM_API_BASE_URL}/warnings/warning/IDQ20098"
    detail_no_info = f"{BOM_API_BASE_URL}/warnings/warning/IDQ20097"
    json_docs: dict[str, object] = {
        list_url: {
            "warnings": [
                {
                    "id": "IDQ21013",
                    "issue_datetime_utc": "2026-10-15T09:00:00Z",
                    "expires_datetime_utc": "2026-10-15T18:00:00Z",
                    "title": "Heatwave warning",
                    "sub_title": "Queensland",
                    "area_summary": None,
                    "severity_code": ["SEV"],
                    "issue_type": "Alert",
                },
                {
                    "id": "IDQ20099",
                    "issue_datetime_utc": "2026-10-15T09:00:00Z",
                    "expires_datetime_utc": "2026-10-15T18:00:00Z",
                    "title": "Flood Watch",
                    "sub_title": "Southeast Coast",
                    "area_summary": None,
                    "severity_code": ["STD"],
                    "issue_type": "Alert",
                },
                {
                    "id": "IDQ20098",
                    "issue_datetime_utc": "2026-10-15T09:00:00Z",
                    "expires_datetime_utc": "2026-10-15T18:00:00Z",
                    "title": "Severe Weather Warning",
                    "sub_title": "Wide Bay",
                    "area_summary": None,
                    "severity_code": ["SEV"],
                    "issue_type": "Alert",
                },
                {
                    "id": "IDQ20097",
                    "issue_datetime_utc": "2026-10-15T09:00:00Z",
                    "expires_datetime_utc": "2026-10-15T18:00:00Z",
                    "title": "Coastal Hazard Warning",
                    "sub_title": "Gold Coast",
                    "area_summary": None,
                    "severity_code": ["STD"],
                    "issue_type": "Alert",
                },
                {
                    "id": "../bad-id",
                    "issue_datetime_utc": "2026-10-15T09:00:00Z",
                    "expires_datetime_utc": "2026-10-15T18:00:00Z",
                    "title": "Marine Wind Warning",
                    "sub_title": "Queensland Waters",
                    "area_summary": None,
                    "severity_code": ["STD"],
                    "issue_type": "Alert",
                },
            ]
        },
        detail_bad_shape: {"errors": [{"code": "DMP-ERR"}]},
        detail_no_info: {"warning": {"id": "IDQ20097"}},
        detail_ok: {
            "warning": {
                "id": "IDQ21013",
                "info": [
                    {
                        "phase": "REN",
                        "severity_code": "SEV",
                        "is_hazard": "true",
                        "area_summary": "Peninsula and Gulf Country",
                    },
                    {
                        "phase": "CAN",
                        "severity_code": "CAN",
                        "is_hazard": "true",
                        "area_summary": "Cancelled District",
                    },
                    {
                        "phase": "REN",
                        "severity_code": "EXT",
                        "is_hazard": "true",
                        "area_summary": "Channel Country",
                    },
                ],
            }
        },
    }
    provider, _ = make_provider(hass, {}, json_documents=json_docs)

    await provider.async_fetch_hazards()
    warnings = await provider.async_fetch_weather_warnings()
    assert [(w.title, w.locations) for w in warnings] == [
        ("Heatwave warning", "Peninsula and Gulf Country; Channel Country"),
        ("Flood Watch", "Southeast Coast"),
        ("Severe Weather Warning", "Wide Bay"),
        ("Coastal Hazard Warning", "Gold Coast"),
        ("Marine Wind Warning", "Queensland Waters"),
    ]
    called = [call.args[0] for call in provider.async_fetch_json.await_args_list]
    assert called.count(detail_ok) == 1
    assert called.count(detail_fail) == 1
    assert called.count(detail_bad_shape) == 1
    assert called.count(detail_no_info) == 1
    assert not any("bad-id" in url for url in called)

    # Second poll reuses cached details (IDQ21013, IDQ20097) but retries unexpected shape (IDQ20098)
    await provider.async_fetch_hazards()
    called_after_second = [call.args[0] for call in provider.async_fetch_json.await_args_list]
    assert called_after_second.count(detail_ok) == 1
    assert called_after_second.count(detail_no_info) == 1
    assert called_after_second.count(detail_bad_shape) == 2

    # Updated issue_datetime_utc re-fetches detail; removed warnings are pruned from cache
    json_docs[list_url] = {
        "warnings": [
            {
                "id": "IDQ21013",
                "issue_datetime_utc": "2026-10-15T09:30:00Z",
                "expires_datetime_utc": "2026-10-15T18:00:00Z",
                "title": "Heatwave warning",
                "sub_title": "Queensland",
                "area_summary": None,
                "severity_code": ["SEV"],
                "issue_type": "Update",
            }
        ]
    }
    json_docs[detail_ok] = {
        "warning": {
            "id": "IDQ21013",
            "info": [{"phase": "REN", "severity_code": "SEV", "area_summary": "Updated Coast"}],
        }
    }
    await provider.async_fetch_hazards()
    warnings = await provider.async_fetch_weather_warnings()
    assert [(w.title, w.locations) for w in warnings] == [("Heatwave warning", "Updated Coast")]
    called_after_third = [call.args[0] for call in provider.async_fetch_json.await_args_list]
    assert called_after_third.count(detail_ok) == 2


async def test_apikey_v1_empty_is_all_clear_and_errors_fallback_to_wmo(hass: HomeAssistant) -> None:
    """Empty apikey/v1 list is an all-clear; WAF 404, malformed JSON and bad coords fall back to WMO CAP."""
    list_url = f"{BOM_API_BASE_URL}/warnings/list?area_type=coordinate&area_code=153.02,-27.47"
    wmo_feed = rss(
        ("AusBoM-IDQ21033-1", "Severe Thunderstorm Warning", "https://cap/1", "Thu, 15 Oct 2026 09:00:00 +0000")
    )
    wmo_docs = {BOM_WMO_FEED_URL: wmo_feed, "https://cap/1": cap("AusBoM-IDQ21033-1")}

    # Valid empty warnings list does NOT fall back to WMO CAP
    clear_provider, clear_text = make_provider(hass, wmo_docs, json_documents={list_url: {"warnings": []}})
    assert await clear_provider.async_fetch_hazards() == []
    assert await clear_provider.async_fetch_weather_warnings() == []
    assert clear_text.await_count == 0

    # Akamai WAF HTML 404, non-JSON decode error, and malformed JSON shape all fall back to WMO CAP
    waf_404 = aiohttp.ClientResponseError(MagicMock(), (), status=404, message="Not Found")
    for failure in (waf_404, ValueError("HTML error page"), {"errors": [{"code": "DMP-E-400"}]}, ["not-a-dict"]):
        provider, _ = make_provider(hass, wmo_docs, json_documents={list_url: failure})
        assert await provider.async_fetch_hazards() == []
        warnings = await provider.async_fetch_weather_warnings()
        assert [w.title for w in warnings] == ["Severe Thunderstorm Warning"]

    # Out-of-range coordinates skip apikey/v1 and go straight to WMO CAP
    bad_coord_provider, _ = make_provider(hass, wmo_docs, location={"latitude": 95.0, "longitude": 153.02})
    assert await bad_coord_provider.async_fetch_hazards() == []
    assert bad_coord_provider.async_fetch_json.await_count == 0
    assert [w.title for w in await bad_coord_provider.async_fetch_weather_warnings()] == ["Severe Thunderstorm Warning"]


async def test_dynamic_data_sources_reflect_active_channel(hass: HomeAssistant) -> None:
    """BoMHazardProvider reports bom_api on primary polls and bom_wmo on WMO CAP fallback polls."""
    list_url = f"{BOM_API_BASE_URL}/warnings/list?area_type=coordinate&area_code=153.02,-27.47"
    wmo_feed = rss(
        ("AusBoM-IDQ21033-1", "Severe Thunderstorm Warning", "https://cap/1", "Thu, 15 Oct 2026 09:00:00 +0000")
    )
    json_docs: dict[str, object] = {list_url: {"warnings": []}}
    wmo_docs = {BOM_WMO_FEED_URL: wmo_feed, "https://cap/1": cap("AusBoM-IDQ21033-1")}
    provider, _ = make_provider(hass, wmo_docs, json_documents=json_docs)

    assert [s.key for s in provider.data_sources] == ["bom_api", "bom_wmo"]

    await provider.async_fetch_hazards()
    assert [s.key for s in provider.data_sources] == ["bom_api"]

    json_docs.pop(list_url)
    await provider.async_fetch_hazards()
    assert [s.key for s in provider.data_sources] == ["bom_wmo"]

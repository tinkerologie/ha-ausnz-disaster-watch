"""Regression tests for HA 2026.12 compatibility, security hardening, and performance (#176)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import pytest
from pytest_homeassistant.common import MockConfigEntry
from pytest_homeassistant.test_util.aiohttp import AiohttpClientMocker

from custom_components.ausnz_disaster_watch.camera import (
    AustralianDisasterWatchCamera,
    async_setup_entry as async_setup_camera,
)
from custom_components.ausnz_disaster_watch.config_flow import is_valid_dashboard_url
from custom_components.ausnz_disaster_watch.const import (
    CONF_COUNCIL_DASHBOARD_URL,
    CONF_EXCLUDE_HAZARD_REDUCTION,
    CONF_LATITUDE,
    CONF_LOCATION_MODE,
    CONF_LOCATION_NAME,
    CONF_LONGITUDE,
    CONF_OVERRIDE_EMERGENCY,
    CONF_RADIUS,
    CONF_STATE,
    CONF_VIC_API_KEY,
    DOMAIN,
    LOCATION_MODE_CUSTOM,
    LOCATION_MODE_HOME,
    STATE_QLD,
)
from custom_components.ausnz_disaster_watch.dam_coordinator import DamStorageCoordinator
from custom_components.ausnz_disaster_watch.dam_operators import HYDRO_TASMANIA_OWNER, HydroLake, async_attach_operators
from custom_components.ausnz_disaster_watch.dams import StorageReading, StorageSite
from custom_components.ausnz_disaster_watch.diagnostics import async_get_config_entry_diagnostics
from custom_components.ausnz_disaster_watch.forecast_coordinator import (
    EnsembleOutlookCoordinator,
    WeatherSignalsCoordinator,
)
from custom_components.ausnz_disaster_watch.forecast_entity import (
    ENSEMBLE_SENSORS,
    WEATHER_SENSORS,
    EnsembleOutlookSensor,
    WeatherSignalSensor,
    WeatherThresholdBinarySensor,
)
from custom_components.ausnz_disaster_watch.geo_location import async_setup_entry as async_setup_geo
from custom_components.ausnz_disaster_watch.models import CanonicalHazard, DisasterCameraItem, HazardType, WarningLevel
from custom_components.ausnz_disaster_watch.providers.base import (
    MAX_RESPONSE_BYTES,
    BaseHazardProvider,
    ProviderUnavailableError,
    async_read_response_bytes,
    async_read_response_text,
    is_safe_public_url,
)
from custom_components.ausnz_disaster_watch.providers.cap import CapDocumentCache
from custom_components.ausnz_disaster_watch.providers.fire_danger import parse_bom_fire_danger
from custom_components.ausnz_disaster_watch.providers.guardian_ims import GuardianDashboard, normalise_dashboard_url
from custom_components.ausnz_disaster_watch.providers.open_meteo import OpenMeteoClient, OpenMeteoError
from custom_components.ausnz_disaster_watch.providers.power_essential import EssentialEnergyOutageSource
from custom_components.ausnz_disaster_watch.river_coordinator import RiverGaugeCoordinator
from custom_components.ausnz_disaster_watch.rivers import (
    GaugeSite,
    RiverSourceError,
    parse_hilltop_data,
    parse_hilltop_sites,
)
from homeassistant.components.binary_sensor import BinarySensorDeviceClass
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.update_coordinator import UpdateFailedUnreachable


class _DummyProvider(BaseHazardProvider):
    @property
    def state_code(self) -> str:
        return STATE_QLD

    async def async_fetch_hazards(self) -> list[CanonicalHazard]:
        return []


@pytest.mark.parametrize(
    ("url", "allow_http", "require_fqdn", "expected"),
    [
        ("https://disaster.moretonbay.qld.gov.au", False, True, True),
        ("http://disaster.moretonbay.qld.gov.au", False, True, False),
        ("http://disaster.moretonbay.qld.gov.au", True, True, True),
        ("https://localhost/api", True, False, False),
        ("https://sub.localhost/api", True, False, False),
        ("https://127.0.0.1/api", True, False, False),
        ("http://169.254.169.254/latest/meta-data/", True, False, False),
        ("https://10.0.0.1/dashboard", True, True, False),
        ("https://172.16.0.1/dashboard", True, True, False),
        ("https://192.168.1.10:8123/", True, True, False),
        ("https://[::1]/", True, True, False),
        ("https://[fe80::1]/", True, True, False),
        ("https://[fc00::1]/", True, True, False),
        ("https://homeassistant.local/", True, True, False),
        ("https://metadata.google.internal/", True, False, False),
        ("https://homeassistant/", True, True, False),
        ("ftp://example.com/file", True, True, False),
        ("file:///etc/passwd", True, False, False),
        ("https://user:pass@example.com/", True, True, False),
        ("https://example.com/path\r\nX-Injected: 1", True, True, False),
    ],
)
def test_is_safe_public_url(url: str, allow_http: bool, require_fqdn: bool, expected: bool) -> None:
    """Public URL validator blocks loopback, private, link-local, metadata, credentials, and non-HTTP schemes."""
    assert is_safe_public_url(url, allow_http=allow_http, require_fqdn=require_fqdn) is expected


def test_normalise_and_validate_dashboard_url_blocks_ssrf() -> None:
    """Dashboard URL normalisation and config-flow validation reject unsafe targets."""
    assert (
        normalise_dashboard_url("https://disaster.moretonbay.qld.gov.au/") == "https://disaster.moretonbay.qld.gov.au"
    )
    assert normalise_dashboard_url("http://127.0.0.1:8123") is None
    assert normalise_dashboard_url("http://169.254.169.254/latest") is None
    assert normalise_dashboard_url("ftp://disaster.moretonbay.qld.gov.au") is None
    assert normalise_dashboard_url("https://[::1]") is None
    assert normalise_dashboard_url("homeassistant") is None

    assert is_valid_dashboard_url("") is True
    assert is_valid_dashboard_url(None) is True
    assert is_valid_dashboard_url("https://disaster.moretonbay.qld.gov.au") is True
    assert is_valid_dashboard_url("http://192.168.1.50:8123") is False
    assert is_valid_dashboard_url("ftp://example.com") is False


async def test_request_refuses_unsafe_redirect_without_retry(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """An HTTP redirect to a private/metadata address fails immediately without retrying."""
    aioclient_mock.get(
        "https://public.example.com/feed.json",
        status=302,
        headers={"Location": "http://169.254.169.254/latest/meta-data/"},
    )
    provider = _DummyProvider(hass, async_get_clientsession(hass), {})

    with patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
        with pytest.raises(aiohttp.ClientError, match="Refused unsafe redirect"):
            await provider.async_fetch_json("https://public.example.com/feed.json")
        mock_sleep.assert_not_called()


async def test_request_strips_sensitive_headers_on_cross_origin_redirect(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Custom API key headers (KeyID) are stripped when redirecting to a different origin."""
    aioclient_mock.get(
        "https://api.example.com/v1/roads",
        status=302,
        headers={"Location": "https://cdn.other-domain.example/v1/roads"},
    )
    aioclient_mock.get(
        "https://cdn.other-domain.example/v1/roads",
        json={"ok": True},
    )
    provider = _DummyProvider(hass, async_get_clientsession(hass), {})

    result = await provider.async_fetch_json("https://api.example.com/v1/roads", headers={"KeyID": "secret-key"})
    assert result == {"ok": True}
    assert len(aioclient_mock.mock_calls) == 2
    assert aioclient_mock.mock_calls[0][3]["KeyID"] == "secret-key"
    assert "KeyID" not in aioclient_mock.mock_calls[1][3]


async def test_request_rejects_oversized_response_body(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Responses declaring Content-Length above MAX_RESPONSE_BYTES are rejected before buffering."""
    aioclient_mock.get(
        "https://public.example.com/huge.json",
        status=200,
        headers={"Content-Length": str(MAX_RESPONSE_BYTES + 1)},
        text="{}",
    )
    provider = _DummyProvider(hass, async_get_clientsession(hass), {})

    with pytest.raises(ValueError, match="exceeds"):
        await provider.async_fetch_json("https://public.example.com/huge.json")


async def test_cap_cache_ignores_unsafe_link() -> None:
    """CAP document loader skips unsafe private/loopback link URLs without calling fetch."""
    cache = CapDocumentCache("test CAP")
    fetch = AsyncMock(return_value="<alert/>")

    loaded = await cache.async_load(fetch, [("item", "key-1", "http://127.0.0.1:8123/secret.xml")])

    assert loaded == []
    fetch.assert_not_called()


async def test_camera_blocks_unsafe_url_and_redirect(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    """Camera snapshots refuse unsafe initial URLs and unsafe redirect targets."""
    coordinator = MagicMock()
    coordinator.entry = MockConfigEntry(domain=DOMAIN, version=1, minor_version=2, data={})
    coordinator.attribution = "Test"
    coordinator.state_code = STATE_QLD
    coordinator.combined_config = {}
    coordinator.cameras = [
        DisasterCameraItem(id="cam_priv", name="Private", image_url="http://192.168.1.5/snap.jpg"),
        DisasterCameraItem(id="cam_redir", name="Redirect", image_url="https://cams.example.com/snap.jpg"),
    ]

    cam_priv = AustralianDisasterWatchCamera(coordinator, "cam_priv")
    cam_priv.hass = hass
    assert await cam_priv.async_camera_image() is None
    assert aioclient_mock.call_count == 0

    aioclient_mock.get(
        "https://cams.example.com/snap.jpg",
        status=302,
        headers={"Location": "http://127.0.0.1:8123/local/secret.jpg"},
    )
    cam_redir = AustralianDisasterWatchCamera(coordinator, "cam_redir")
    cam_redir.hass = hass
    assert await cam_redir.async_camera_image() is None
    assert aioclient_mock.call_count == 1


async def test_options_settings_rejects_unsafe_dashboard_url(hass: HomeAssistant) -> None:
    """Options settings step rejects private/loopback council dashboard URLs."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        minor_version=2,
        data={
            CONF_STATE: STATE_QLD,
            CONF_LOCATION_MODE: LOCATION_MODE_HOME,
            CONF_RADIUS: 50,
            CONF_OVERRIDE_EMERGENCY: True,
            CONF_EXCLUDE_HAZARD_REDUCTION: True,
        },
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"next_step_id": "settings"})
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_RADIUS: 50,
            CONF_OVERRIDE_EMERGENCY: True,
            CONF_EXCLUDE_HAZARD_REDUCTION: True,
            CONF_COUNCIL_DASHBOARD_URL: "http://169.254.169.254/latest/meta-data/",
        },
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {CONF_COUNCIL_DASHBOARD_URL: "invalid_dashboard_url"}


async def test_defusedxml_dtd_forbidden_handled_cleanly(hass: HomeAssistant) -> None:
    """XML documents with DOCTYPE declarations raise domain errors instead of unhandled DTDForbidden."""
    dtd_doc = "<!DOCTYPE html><html><body>Error</body></html>"

    with pytest.raises(RiverSourceError):
        parse_hilltop_sites("test", dtd_doc)
    with pytest.raises(RiverSourceError):
        parse_hilltop_data("test", dtd_doc)
    with pytest.raises(ProviderUnavailableError):
        parse_bom_fire_danger(dtd_doc, "QLD_FW015", "Southeast Coast")

    essential = EssentialEnergyOutageSource(hass, async_get_clientsession(hass), {})
    with (
        patch.object(essential, "async_fetch_feed_text", AsyncMock(return_value=dtd_doc)),
        pytest.raises(ProviderUnavailableError),
    ):
        await essential._async_fetch_outages()


async def test_guardian_dashboard_deduplicates_concurrent_fetch_and_guards_generation(hass: HomeAssistant) -> None:
    """Concurrent fetch() calls share one HTTP request, and stale-generation fetches do not poison the next poll."""
    provider = _DummyProvider(hass, async_get_clientsession(hass), {})
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0

    async def slow_fetch(_url: str) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return {"poll": calls}

    provider.async_fetch_json = slow_fetch  # type: ignore[method-assign]
    dashboard = GuardianDashboard(provider, "https://disaster.moretonbay.qld.gov.au")

    t1 = asyncio.create_task(dashboard.fetch("getTemplateWidgets"))
    t2 = asyncio.create_task(dashboard.fetch("getTemplateWidgets"))
    await started.wait()
    release.set()
    r1, r2 = await asyncio.gather(t1, t2)
    assert r1 == r2 == {"poll": 1}
    assert calls == 1

    # Start poll 1, advance to poll 2 before poll 1 finishes; poll 1's late result must not populate poll 2's cache
    started.clear()
    release.clear()
    dashboard.start_poll()
    stale_task = asyncio.create_task(dashboard.fetch("bom"))
    await started.wait()
    dashboard.start_poll()
    release.set()
    await stale_task
    assert "bom" not in dashboard._poll_cache


async def test_coordinators_raise_update_failed_unreachable(hass: HomeAssistant) -> None:
    """Sub-coordinators raise HA 2026.12 UpdateFailedUnreachable when upstream feeds are unreachable."""
    entry = MockConfigEntry(domain=DOMAIN, version=1, minor_version=2, data={CONF_STATE: STATE_QLD})
    entry.add_to_hass(hass)

    site = GaugeSite("qld", "142202A", "Test River", -27.3, 152.9)
    river_coord = RiverGaugeCoordinator(hass, entry, [site])
    with (
        patch(
            "custom_components.ausnz_disaster_watch.river_coordinator.async_fetch_readings",
            AsyncMock(return_value=({}, {site.key})),
        ),
        pytest.raises(UpdateFailedUnreachable),
    ):
        await river_coord._async_update_data()

    storage = StorageSite("3922223", "Wivenhoe", -27.39, 152.61, "w00191", ("1",), ("2",), 1165238.0, 67.0)
    dam_coord = DamStorageCoordinator(hass, entry, [storage])
    with (
        patch(
            "custom_components.ausnz_disaster_watch.dam_coordinator.async_fetch_readings",
            AsyncMock(side_effect=Exception("unused")),
        ),
        patch(
            "custom_components.ausnz_disaster_watch.dam_coordinator.async_fetch_operator_readings",
            AsyncMock(return_value={}),
        ),
    ):
        from custom_components.ausnz_disaster_watch.dams import DamSourceError  # noqa: PLC0415

        with (
            patch(
                "custom_components.ausnz_disaster_watch.dam_coordinator.async_fetch_readings",
                AsyncMock(side_effect=DamSourceError("down")),
            ),
            pytest.raises(UpdateFailedUnreachable),
        ):
            await dam_coord._async_update_data()

    client = OpenMeteoClient(async_get_clientsession(hass))
    weather_coord = WeatherSignalsCoordinator(hass, entry, client, (-27.3, 152.9))
    with (
        patch.object(client, "async_get_forecast", AsyncMock(side_effect=OpenMeteoError("down"))),
        pytest.raises(UpdateFailedUnreachable),
    ):
        await weather_coord._async_update_data()


async def test_attach_operators_does_not_refetch_hydro_tasmania(hass: HomeAssistant) -> None:
    """Options-flow operator matching reuses already-fetched Hydro Tasmania lake data without re-fetching."""
    now = datetime(2026, 12, 13, 0, 0, tzinfo=UTC)
    site = StorageSite("999", "Great Lake", -41.9, 146.7, HYDRO_TASMANIA_OWNER, ("1",), ("2",), 2000.0, 1031.5)
    reading = StorageReading(site=site, observed_at=now, volume_ml=1000.0, level_m=1030.0, change_24h_ml=None)
    lake = HydroLake(name="Great Lake", metres_below_full=1.5, spilling=False)

    with (
        patch(
            "custom_components.ausnz_disaster_watch.dam_operators.async_hydro_lakes",
            AsyncMock(return_value=([lake], now.date())),
        ) as mock_hydro,
        patch(
            "custom_components.ausnz_disaster_watch.dam_operators.async_fetch_operator_readings",
            AsyncMock(side_effect=AssertionError("should not re-fetch operator readings")),
        ),
    ):
        attached = await async_attach_operators(async_get_clientsession(hass), [reading], now)

    mock_hydro.assert_awaited_once()
    assert len(attached) == 1
    assert attached[0].site.operator_id == "Great Lake"


async def test_diagnostics_redacts_uppercase_fields_and_exception_secrets(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
) -> None:
    """Diagnostics redacts uppercase ArcGIS fields and scrubs configured secrets from last_exception."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        minor_version=2,
        data=dict(mock_config_entry.data),
        options={CONF_VIC_API_KEY: "super-secret-vic-key"},
    )
    entry.add_to_hass(hass)
    hazard = CanonicalHazard(
        id="QLD_QFD_1",
        source="QFD",
        title="Smoke",
        hazard_type=HazardType.BUSHFIRE,
        warning_level=WarningLevel.ADVICE,
        latitude=-27.2,
        longitude=152.9,
        raw_properties={
            "Latitude": -27.2,
            "Longitude": 152.9,
            "Location": "123 Secret St",
            "creator": "alice@example.com",
        },
    )
    provider = AsyncMock()
    provider.async_fetch_hazards.return_value = [hazard]
    with patch(
        "custom_components.ausnz_disaster_watch.coordinator.get_providers_for_config",
        return_value=[provider],
    ):
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    entry.runtime_data.last_exception = RuntimeError(
        "Failed fetching https://disaster.moretonbay.qld.gov.au with key super-secret-vic-key"
    )
    diag = await async_get_config_entry_diagnostics(hass, entry)

    raw = diag["hazards"][0]["raw_properties"]
    assert raw["Latitude"] == "**REDACTED**"
    assert raw["Longitude"] == "**REDACTED**"
    assert raw["Location"] == "**REDACTED**"
    assert raw["creator"] == "**REDACTED**"
    assert "super-secret-vic-key" not in (diag["coordinator"]["last_exception"] or "")
    assert "moretonbay" not in (diag["coordinator"]["last_exception"] or "")


async def test_forecast_entities_safe_when_coordinator_data_is_none(hass: HomeAssistant) -> None:
    """Forecast entity properties handle coordinator.data is None without AttributeError."""
    entry = MockConfigEntry(domain=DOMAIN, version=1, minor_version=2, data={CONF_STATE: STATE_QLD})
    main = MagicMock()
    main.entry = entry
    main.state_code = STATE_QLD
    main.combined_config = {}
    main.attribution = "Test"
    weather_coord = WeatherSignalsCoordinator(
        hass, entry, OpenMeteoClient(async_get_clientsession(hass)), (-27.3, 152.9)
    )
    weather_coord.data = None  # type: ignore[assignment]

    sensor = WeatherSignalSensor(main, weather_coord, WEATHER_SENSORS[0])
    assert sensor.native_value is None
    assert sensor.extra_state_attributes["window_start"] is None

    binary = WeatherThresholdBinarySensor(
        main,
        weather_coord,
        "damaging_gusts_forecast",
        device_class=BinarySensorDeviceClass.SAFETY,
        peak_fn=lambda signals: signals.max_wind_gust,
        threshold=90.0,
    )
    assert binary.is_on is None
    assert binary.extra_state_attributes["forecast_maximum"] is None

    ensemble_coord = EnsembleOutlookCoordinator(
        hass, entry, OpenMeteoClient(async_get_clientsession(hass)), (-27.3, 152.9)
    )
    ensemble_coord.data = None  # type: ignore[assignment]
    ensemble_sensor = EnsembleOutlookSensor(main, ensemble_coord, ENSEMBLE_SENSORS[0])
    assert ensemble_sensor.native_value is None
    assert ensemble_sensor.extra_state_attributes["threshold_mm_24h"] == ensemble_coord.threshold


def test_url_edge_cases() -> None:
    """Cover malformed IPv6, out-of-range port, non-string, and scheme-less public URL edge cases."""
    assert is_safe_public_url("https://[invalid") is False
    assert is_safe_public_url("https://example.com:0/") is False
    assert is_safe_public_url("https://example.com:99999/") is False
    assert normalise_dashboard_url("https://[invalid") is None
    assert is_valid_dashboard_url(12345) is False
    assert is_valid_dashboard_url("disaster.moretonbay.qld.gov.au") is True


async def test_request_edge_cases_and_stream_limits(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    """Cover unsafe initial URL, invalid redirect, POST 302->GET, and streamed/text size caps."""
    provider = _DummyProvider(hass, async_get_clientsession(hass), {})

    with pytest.raises(aiohttp.ClientError, match="Refused unsafe URL"):
        await provider.async_fetch_json("http://127.0.0.1/secret.json")

    aioclient_mock.get("https://public.example.com/bad-redir", status=302, headers={})
    with patch("asyncio.sleep", new_callable=AsyncMock), pytest.raises(aiohttp.ClientError, match="redirects"):
        await provider.async_fetch_json("https://public.example.com/bad-redir")

    aioclient_mock.post(
        "https://public.example.com/post-redir",
        status=302,
        headers={"Location": "https://public.example.com/final"},
    )
    aioclient_mock.get("https://public.example.com/final", json={"done": True})
    assert await provider.async_post_json("https://public.example.com/post-redir", {"a": 1}, "test") == {"done": True}

    # Streamed chunk limit exceeded (no Content-Length header)
    aioclient_mock.get("https://public.example.com/stream", status=200, content=b"x" * 64)
    async with async_get_clientsession(hass).get("https://public.example.com/stream") as resp:
        with pytest.raises(ValueError, match="exceeds"):
            await async_read_response_bytes(resp, max_bytes=32)

    # Mock text fallback exceeding max_bytes
    mock_resp = MagicMock()
    mock_resp.headers = {}
    mock_resp.content = None
    mock_resp.text = AsyncMock(return_value="a" * 64)
    with pytest.raises(ValueError, match="exceeds"):
        await async_read_response_text(mock_resp, max_bytes=32)


async def test_camera_redirects_and_unload_guards(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    """Camera follows safe redirects, rejects missing-Location redirects, and ignores post-unload syncs."""
    jpeg = b"\xff\xd8\xff\xe0\x00\x10JFIF"
    coordinator = MagicMock()
    coordinator.entry = MockConfigEntry(domain=DOMAIN, version=1, minor_version=2, data={})
    coordinator.attribution = "Test"
    coordinator.state_code = STATE_QLD
    coordinator.combined_config = {}
    coordinator.cameras = [
        DisasterCameraItem(id="cam_ok", name="OK", image_url="https://cams.example.com/start.jpg"),
        DisasterCameraItem(id="cam_bad", name="Bad", image_url="https://cams.example.com/no-loc.jpg"),
    ]

    aioclient_mock.get(
        "https://cams.example.com/start.jpg",
        status=302,
        headers={"Location": "https://cdn.example.com/final.jpg"},
    )
    aioclient_mock.get("https://cdn.example.com/final.jpg", status=200, content=jpeg)
    cam_ok = AustralianDisasterWatchCamera(coordinator, "cam_ok")
    cam_ok.hass = hass
    assert await cam_ok.async_camera_image() == jpeg

    aioclient_mock.get("https://cams.example.com/no-loc.jpg", status=302, headers={})
    cam_bad = AustralianDisasterWatchCamera(coordinator, "cam_bad")
    cam_bad.hass = hass
    assert await cam_bad.async_camera_image() is None

    # Unload guard for camera and geo_location sync callbacks
    entry = MockConfigEntry(domain=DOMAIN, version=1, minor_version=2, data={CONF_STATE: STATE_QLD})
    entry.add_to_hass(hass)
    listeners: list[Any] = []
    coord = MagicMock()
    coord.entry = entry
    coord.config_entry = entry
    coord.cameras = []
    coord.data = None
    coord.last_update_success = False
    coord.async_add_listener = lambda cb: (listeners.append(cb), lambda: None)[1]
    entry.runtime_data = coord

    unloads: list[Any] = []
    orig_on_unload = entry.async_on_unload
    entry.async_on_unload = lambda cb: (unloads.append(cb), orig_on_unload(cb))[1]  # type: ignore[method-assign]

    await async_setup_camera(hass, entry, MagicMock())
    await async_setup_geo(hass, entry, MagicMock())
    for cb in unloads:
        cb()
    for cb in listeners:
        cb()


async def test_config_flow_dashboard_url_and_radius_validation(hass: HomeAssistant) -> None:
    """Location, reconfigure, and settings steps reject invalid dashboard URLs and bad radius values."""
    # Location step invalid dashboard URL
    res = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    res = await hass.config_entries.flow.async_configure(
        res["flow_id"],
        {
            CONF_STATE: STATE_QLD,
            CONF_LOCATION_MODE: LOCATION_MODE_CUSTOM,
            CONF_RADIUS: 50,
            CONF_OVERRIDE_EMERGENCY: True,
            CONF_EXCLUDE_HAZARD_REDUCTION: True,
        },
    )
    res = await hass.config_entries.flow.async_configure(
        res["flow_id"],
        {
            "preset_council": "custom",
            CONF_LOCATION_NAME: "Home",
            CONF_LATITUDE: -27.2,
            CONF_LONGITUDE: 152.9,
            CONF_COUNCIL_DASHBOARD_URL: "http://127.0.0.1:8123",
        },
    )
    assert res["type"] is FlowResultType.FORM
    assert res["errors"] == {CONF_COUNCIL_DASHBOARD_URL: "invalid_dashboard_url"}

    # Reconfigure step invalid dashboard URL
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        minor_version=2,
        data={
            CONF_STATE: STATE_QLD,
            CONF_LOCATION_MODE: LOCATION_MODE_HOME,
            CONF_LOCATION_NAME: "Home",
            CONF_RADIUS: 50,
            CONF_OVERRIDE_EMERGENCY: True,
            CONF_EXCLUDE_HAZARD_REDUCTION: True,
        },
    )
    entry.add_to_hass(hass)
    reconf = await entry.start_reconfigure_flow(hass)
    reconf = await hass.config_entries.flow.async_configure(
        reconf["flow_id"],
        {
            CONF_STATE: STATE_QLD,
            CONF_LOCATION_MODE: LOCATION_MODE_HOME,
            CONF_LOCATION_NAME: "Home",
            CONF_LATITUDE: -27.2,
            CONF_LONGITUDE: 152.9,
            CONF_RADIUS: 50,
            CONF_OVERRIDE_EMERGENCY: True,
            CONF_EXCLUDE_HAZARD_REDUCTION: True,
            CONF_COUNCIL_DASHBOARD_URL: "http://10.0.0.1/internal",
        },
    )
    assert reconf["type"] is FlowResultType.FORM
    assert reconf["errors"] == {CONF_COUNCIL_DASHBOARD_URL: "invalid_dashboard_url"}

    # Settings step invalid radius (non-numeric and out-of-range)
    opt = await hass.config_entries.options.async_init(entry.entry_id)
    opt = await hass.config_entries.options.async_configure(opt["flow_id"], {"next_step_id": "settings"})
    flow_handler = hass.config_entries.options._progress[opt["flow_id"]]
    bad_type = await flow_handler.async_step_settings({CONF_RADIUS: "not-a-number"})
    assert bad_type["type"] is FlowResultType.FORM
    assert bad_type["errors"] == {CONF_RADIUS: "invalid_config"}
    out_of_range = await flow_handler.async_step_settings({CONF_RADIUS: 9999})
    assert out_of_range["type"] is FlowResultType.FORM
    assert out_of_range["errors"] == {CONF_RADIUS: "invalid_config"}

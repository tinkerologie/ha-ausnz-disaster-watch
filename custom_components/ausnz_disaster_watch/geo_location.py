"""Geolocation platform for Australian Disaster Watch.

Renders active emergency incidents as interactive pins on Home Assistant map with
dynamic lifecycle management (adding and removing entities cleanly).
"""

from __future__ import annotations

import hashlib
import logging
from typing import Any, Final

from homeassistant.components.geo_location import GeolocationEvent
from homeassistant.components.geo_location.const import DOMAIN as GEO_LOCATION_DOMAIN
from homeassistant.const import UnitOfLength
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import slugify

from . import AusNZDisasterWatchConfigEntry
from .const import DOMAIN, NEAREST_CAMERA_KM
from .coordinator import AustralianDisasterWatchCoordinator, calculate_haversine_distance
from .entity import camera_unique_id
from .entity_lifecycle import async_remove_registry_entries, snapshot_is_complete
from .models import CanonicalHazard

_LOGGER = logging.getLogger(__name__)

# Entities only read coordinator data; the coordinator does all fetching
PARALLEL_UPDATES = 0

# geo_location triggers and the map card filter on ``source``; like the core feed
# integrations, every event from this integration shares one constant source (#18).
SOURCE: Final = DOMAIN

# Longest hazard-ID slug used in an entity ID before it is shortened with a digest.
MAX_HAZARD_SLUG_LENGTH: Final = 60
_DIGEST_LENGTH: Final = 8


def hazard_object_id(hazard_id: str) -> str:
    """Return a short, stable entity object ID for a hazard ID.

    Entity IDs come from the provider hazard ID, never from the headline, so they stay
    short and survive headline edits and restarts. Long IDs are truncated and given a
    digest of the full ID so two hazards with the same prefix do not collide.
    """
    slug = slugify(hazard_id)
    if len(slug) > MAX_HAZARD_SLUG_LENGTH:
        digest = hashlib.sha256(hazard_id.encode()).hexdigest()[:_DIGEST_LENGTH]
        slug = f"{slug[: MAX_HAZARD_SLUG_LENGTH - _DIGEST_LENGTH - 1].rstrip('_')}_{digest}"
    return f"{DOMAIN}_{slug}"


def hazard_translation_key(hazard: CanonicalHazard) -> str:
    """Return the translation key (and so the icons.json icon) of a hazard's type."""
    return hazard.hazard_type.name.lower()


def current_hazards(coordinator: AustralianDisasterWatchCoordinator) -> dict[str, CanonicalHazard]:
    """Return the coordinator's current hazards keyed by hazard ID."""
    data: Any = coordinator.data
    if not data:
        return {}
    if isinstance(data, dict):
        return {str(k): v for k, v in data.items() if isinstance(v, CanonicalHazard)}
    hazards = getattr(data, "hazards", None)
    if isinstance(hazards, dict):
        return hazards
    return {}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AusNZDisasterWatchConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Australian Disaster Watch geolocation entities from a config entry."""
    coordinator = entry.runtime_data
    registered_entities: dict[str, AustralianDisasterWatchGeolocationEvent] = {}
    entity_registry = er.async_get(hass)
    registry_cleaned = False
    unloaded = False

    @callback
    def _mark_unloaded() -> None:
        nonlocal unloaded
        unloaded = True

    entry.async_on_unload(_mark_unloaded)

    @callback
    def _sync_entities() -> None:
        """Dynamically add new incidents and remove expired ones on coordinator update."""
        nonlocal registry_cleaned
        if unloaded:
            return
        current_data = current_hazards(coordinator)

        # Events are transient: registry entries left behind by hazards that ended while Home
        # Assistant was stopped would otherwise come back as "unavailable" entities. Cleaned
        # once per setup, after the first refresh that heard from every feed (#92).
        if not registry_cleaned and snapshot_is_complete(coordinator):
            registry_cleaned = True
            keep = {f"{entry.entry_id}_{hazard_id}" for hazard_id in {*current_data, *registered_entities}}
            async_remove_registry_entries(hass, entry.entry_id, (GEO_LOCATION_DOMAIN,), keep)

        new_entities: list[AustralianDisasterWatchGeolocationEvent] = []

        # Instantiate new entities for newly appeared incidents
        for hazard_id, hazard in current_data.items():
            if hazard_id not in registered_entities:
                entity = AustralianDisasterWatchGeolocationEvent(coordinator, entry.entry_id, hazard_id, hazard)
                registered_entities[hazard_id] = entity
                new_entities.append(entity)

        # Remove entities that have cleared from upstream feeds, but only after a refresh
        # that heard from every feed (#16). Removing the registry entry removes the entity
        # and its state; events are transient.
        complete = snapshot_is_complete(coordinator)
        expired_ids = [
            hazard_id
            for hazard_id, entity in registered_entities.items()
            if hazard_id not in current_data
            and (complete or (coordinator.last_update_success and entity.source_is_fresh))
        ]
        for hazard_id in expired_ids:
            entity = registered_entities.pop(hazard_id)
            if entity_registry.async_get(entity.entity_id) is not None:
                entity_registry.async_remove(entity.entity_id)
            elif entity.hass is not None:
                entity.hass.async_create_task(entity.async_remove(force_remove=True))

        if new_entities:
            async_add_entities(new_entities)

    # Initial registration
    _sync_entities()

    # Listen for coordinator updates
    entry.async_on_unload(coordinator.async_add_listener(_sync_entities))


class AustralianDisasterWatchGeolocationEvent(CoordinatorEntity[AustralianDisasterWatchCoordinator], GeolocationEvent):
    """Geolocation event entity representing an active disaster hazard or warning.

    Follows the core feed integrations (e.g. ``geonetnz_quakes``): a constant ``source``,
    the headline as the name and a ``<entry_id>_<hazard_id>`` unique ID. The registry
    entry is removed when the event ends.
    """

    _attr_unit_of_measurement = UnitOfLength.KILOMETERS
    _attr_source = SOURCE

    def __init__(
        self,
        coordinator: AustralianDisasterWatchCoordinator,
        entry_id: str,
        hazard_id: str,
        hazard: CanonicalHazard,
    ) -> None:
        """Initialize geolocation event."""
        super().__init__(coordinator)
        self.hazard_id = hazard_id
        self._attr_unique_id = f"{entry_id}_{hazard_id}"
        self.entity_id = f"{GEO_LOCATION_DOMAIN}.{hazard_object_id(hazard_id)}"
        self._hazard = hazard
        self._attr_name = hazard.title
        # Icons come from icons.json, one translation key per hazard type
        self._attr_translation_key = hazard_translation_key(hazard)

    @property
    def hazard(self) -> CanonicalHazard:
        """Return the last known hazard (kept while the entity is being removed)."""
        return self._hazard

    @property
    def source_is_fresh(self) -> bool:
        """Return whether absence from this incident's source is authoritative."""
        key = self._hazard.source_key
        coverage = getattr(self.coordinator.data, "source_coverage", ())
        source = next((item for item in coverage if item.key == key), None)
        return source is not None and source.status == "ok"

    @property
    def available(self) -> bool:
        """Hide absent incidents while preserving their registry identity."""
        return super().available and self.hazard_id in current_hazards(self.coordinator)

    @callback
    def _handle_coordinator_update(self) -> None:
        """Refresh the cached hazard from coordinator data, then write state."""
        if (hazard := current_hazards(self.coordinator).get(self.hazard_id)) is not None:
            self._hazard = hazard
            self._attr_name = hazard.title
            if (key := hazard_translation_key(hazard)) != self._attr_translation_key:
                self._attr_translation_key = key
                # The frontend reads the icon key from the registry, which keeps the key it was added with
                registry = er.async_get(self.hass)
                if registry.async_get(self.entity_id) is not None:
                    registry.async_update_entity(self.entity_id, translation_key=key)
        super()._handle_coordinator_update()

    @property
    def attribution(self) -> str | None:
        """Return the attribution of the feed this hazard came from (#34)."""
        return self.hazard.attribution or self.coordinator.attribution

    @property
    def distance(self) -> float | None:
        """Return distance in kilometres from configured home / center point."""
        if self._hazard.distance_km is not None:
            return round(self._hazard.distance_km, 2)
        return None

    @property
    def latitude(self) -> float | None:
        """Return event latitude (centroid)."""
        return self._hazard.latitude

    @property
    def longitude(self) -> float | None:
        """Return event longitude (centroid)."""
        return self._hazard.longitude

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return safe scalar state attributes (guaranteed < 16 KB SQLite limit).

        The agency is exposed as ``agency``; the ``source`` state attribute stays the
        integration-level platform source used by geo_location triggers and map cards.
        ``entry_id`` lets the dashboard cards scope incidents to one config entry: the
        frontend's entity registry entries do not carry the config entry (#26).
        """
        attrs = self._hazard.to_safe_attributes()
        attrs["agency"] = attrs.pop("source")
        attrs["integration"] = DOMAIN
        attrs["entry_id"] = self.coordinator.config_entry.entry_id
        if (camera := self._nearest_camera()) is not None:
            attrs["nearest_camera"] = camera
        return attrs

    def _nearest_camera(self) -> dict[str, Any] | None:
        """Return the nearest camera entity within NEAREST_CAMERA_KM of the hazard, or None (#70)."""
        best: tuple[float, str, str] | None = None
        h_lat = self._hazard.latitude
        h_lon = self._hazard.longitude
        for camera in self.coordinator.cameras:
            if camera.latitude is None or camera.longitude is None:
                continue
            # Fast bounding-box reject before Haversine (5 km is <0.05° lat and <0.10° lon across AU/NZ)
            if abs(camera.latitude - h_lat) > 0.06 or abs(camera.longitude - h_lon) > 0.12:
                continue
            distance = calculate_haversine_distance(h_lat, h_lon, camera.latitude, camera.longitude)
            if distance <= NEAREST_CAMERA_KM and (best is None or distance < best[0]):
                best = (distance, camera.id, camera.name)
        if best is None or self.hass is None:
            return None
        unique_id = camera_unique_id(self.coordinator.config_entry.entry_id, best[1])
        entity_id = er.async_get(self.hass).async_get_entity_id("camera", DOMAIN, unique_id)
        if entity_id is None:
            return None
        return {"entity_id": entity_id, "name": best[2], "distance_km": round(best[0], 1)}


AusNZDisasterWatchGeolocationEvent = AustralianDisasterWatchGeolocationEvent
AustralianEmergencyHazardGeolocationEvent = AustralianDisasterWatchGeolocationEvent

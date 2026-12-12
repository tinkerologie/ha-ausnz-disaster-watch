"""Binary sensor platform for Australian Disaster Watch."""

from __future__ import annotations

from collections import Counter
from datetime import timedelta
from typing import Any

from homeassistant.components.binary_sensor import (
    # Re-exported by the package without __all__; core imports it the same way.
    BinarySensorDeviceClass,  # pyright: ignore[reportPrivateImportUsage]
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import AusNZDisasterWatchConfigEntry
from .const import (
    ATTR_HIGHEST_WARNING_LEVEL,
    ATTR_INCIDENT_COUNT,
    ATTR_NEAREST_INCIDENT_DISTANCE,
    ATTR_NEAREST_INCIDENT_TITLE,
    CONF_ENABLE_TSUNAMI,
    STATE_NZ,
)
from .coordinator import AustralianDisasterWatchCoordinator
from .dam_sensor import async_setup_dam_binary_sensors
from .entity import AustralianDisasterWatchEntity
from .entity_lifecycle import tracks_entities
from .forecast_entity import forecast_binary_sensors
from .models import CALL_TO_ACTION_MAX_LENGTH, CanonicalHazard, HazardProvenance, RoadEventCategory
from .providers.fire_danger import local_today
from .providers.sources import attribution_for, national_feed_attribution
from .river_binary_sensor import async_setup_river_alert_sensors

# Entities only read coordinator data; the coordinator does all fetching
PARALLEL_UPDATES = 0


@tracks_entities(Platform.BINARY_SENSOR)
async def async_setup_entry(
    hass: HomeAssistant,
    entry: AusNZDisasterWatchConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Australian Disaster Watch binary sensors."""
    coordinator = entry.runtime_data

    entities: list[BinarySensorEntity] = [
        EmergencyWarningNearbyBinarySensor(coordinator),
        IssuedWarningNearbyBinarySensor(coordinator),
        InsideWarningAreaBinarySensor(coordinator),
        ActiveHazardsNearbyBinarySensor(coordinator),
        PowerOutageActiveBinarySensor(coordinator),
        RoadClosureNearbyBinarySensor(coordinator),
        FloodedRoadNearbyBinarySensor(coordinator),
        *forecast_binary_sensors(coordinator),
    ]
    if coordinator.state_code != STATE_NZ:
        entities.append(TotalFireBanBinarySensor(coordinator))
    if coordinator.combined_config.get(CONF_ENABLE_TSUNAMI, False):
        entities.append(TsunamiWarningBinarySensor(coordinator))
    async_add_entities(entities)
    async_setup_river_alert_sensors(hass, entry, async_add_entities)
    async_setup_dam_binary_sensors(hass, entry, async_add_entities)


class EmergencyWarningNearbyBinarySensor(AustralianDisasterWatchEntity, BinarySensorEntity):
    """Binary sensor that turns on if an Emergency Warning or Watch and Act is active nearby."""

    _attr_device_class = BinarySensorDeviceClass.SAFETY
    _attr_translation_key = "emergency_warning_nearby"

    def __init__(self, coordinator: AustralianDisasterWatchCoordinator) -> None:
        """Initialize binary sensor."""
        super().__init__(coordinator, "emergency_warning_nearby")

    @property
    def is_on(self) -> bool:
        """Return True if an emergency warning or watch and act is active in perimeter."""
        return self.coordinator.has_emergency_warning_nearby

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return alert attributes for automation logic."""
        nearest = self.coordinator.nearest_hazard
        return {
            **self.coordinator.coverage_attributes,
            ATTR_HIGHEST_WARNING_LEVEL: self.coordinator.highest_warning_level.value,
            ATTR_INCIDENT_COUNT: len(self.coordinator.active_hazards),
            ATTR_NEAREST_INCIDENT_TITLE: nearest.title if nearest else None,
            ATTR_NEAREST_INCIDENT_DISTANCE: (
                round(nearest.distance_km, 2) if nearest and nearest.distance_km is not None else None
            ),
        }


class IssuedWarningNearbyBinarySensor(AustralianDisasterWatchEntity, BinarySensorEntity):
    """Report an agency-issued warning within the configured radius."""

    entity_description = BinarySensorEntityDescription(
        key="issued_warning_nearby",
        translation_key="issued_warning_nearby",
        device_class=BinarySensorDeviceClass.SAFETY,
    )

    def __init__(self, coordinator: AustralianDisasterWatchCoordinator) -> None:
        """Initialize the agency warning signal."""
        super().__init__(coordinator, "issued_warning_nearby")

    @property
    def is_on(self) -> bool | None:
        """Use strict radius and reserve off for complete coverage."""
        if self._warnings:
            return True
        return False if self.coordinator.coverage_complete else None

    @property
    def _warnings(self) -> list[CanonicalHazard]:
        return sorted(
            (
                hazard
                for hazard in self.coordinator.active_hazards
                if hazard.provenance is HazardProvenance.ISSUED_WARNING
                and hazard.distance_km is not None
                and hazard.distance_km <= self.coordinator.radius_km
            ),
            key=lambda hazard: (hazard.warning_level.severity_rank, not hazard.stale),
            reverse=True,
        )

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose the leading warning's provenance and source details."""
        warnings = self._warnings
        return {
            **self.coordinator.coverage_attributes,
            "warning_count": len(warnings),
            **(warnings[0].to_safe_attributes() if warnings else {}),
        }


class InsideWarningAreaBinarySensor(AustralianDisasterWatchEntity, BinarySensorEntity):
    """Binary sensor that turns on while the monitored point is inside a warning area (#30).

    Only warnings published with an area count (Advice or higher); a warning given only as a
    point never turns it on. Attributes are scalars; the polygons are never exposed.
    """

    _attr_device_class = BinarySensorDeviceClass.SAFETY
    _attr_translation_key = "inside_warning_area"

    def __init__(self, coordinator: AustralianDisasterWatchCoordinator) -> None:
        """Initialize binary sensor."""
        super().__init__(coordinator, "inside_warning_area")

    @property
    def is_on(self) -> bool:
        """Return True if the monitored point is inside an Advice or higher warning area."""
        return self.coordinator.is_inside_warning_area

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the number of containing warnings and the most severe one."""
        inside = self.coordinator.inside_warning_hazards
        top = inside[0] if inside else None
        return {
            **self.coordinator.coverage_attributes,
            "warning_count": len(inside),
            "warning_level": top.warning_level.value if top else None,
            "warning_title": top.title if top else None,
            "call_to_action": top.call_to_action[:CALL_TO_ACTION_MAX_LENGTH] if top and top.call_to_action else None,
        }


class ActiveHazardsNearbyBinarySensor(AustralianDisasterWatchEntity, BinarySensorEntity):
    """Binary sensor that turns on if any active hazard is within the configured perimeter."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_translation_key = "active_hazards_nearby"

    def __init__(self, coordinator: AustralianDisasterWatchCoordinator) -> None:
        """Initialize binary sensor."""
        super().__init__(coordinator, "active_hazards_nearby")

    @property
    def is_on(self) -> bool:
        """Return True if any hazard exists in perimeter."""
        return len(self.coordinator.active_hazards) > 0

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return attributes."""
        return {
            **self.coordinator.coverage_attributes,
            ATTR_INCIDENT_COUNT: len(self.coordinator.active_hazards),
            ATTR_HIGHEST_WARNING_LEVEL: self.coordinator.highest_warning_level.value,
        }


class PowerOutageActiveBinarySensor(AustralianDisasterWatchEntity, BinarySensorEntity):
    """Binary sensor that turns on if any active power outage exists in the region."""

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_translation_key = "power_outage_active"

    def __init__(self, coordinator: AustralianDisasterWatchCoordinator) -> None:
        """Initialize power outage binary sensor."""
        super().__init__(coordinator, "power_outage_active")

    @property
    def is_on(self) -> bool:
        """Return True if any power outages exist."""
        return len(self.coordinator.power_outages) > 0

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return outage counts."""
        outages = self.coordinator.power_outages
        return {
            "outages_count": len(outages),
            "customers_affected": sum(o.customers_affected for o in outages),
        }


class RoadClosureNearbyBinarySensor(AustralianDisasterWatchEntity, BinarySensorEntity):
    """Binary sensor that turns on for a road closure, flooded road or road hazard in perimeter.

    Planned roadworks and special events never turn it on (#29).
    """

    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_translation_key = "road_closure_nearby"

    def __init__(self, coordinator: AustralianDisasterWatchCoordinator) -> None:
        """Initialize road closure binary sensor."""
        super().__init__(coordinator, "road_closure_nearby")

    @property
    def available(self) -> bool:
        """Return False while a statewide road feed is down, so an outage is not read as all-clear."""
        return super().available and not self.coordinator.road_feeds_failed

    @property
    def is_on(self) -> bool:
        """Return True if any unplanned road closure, flooding or hazard exists."""
        return any(not item.is_planned for item in self.coordinator.road_closures)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return closure counts by category."""
        items = self.coordinator.road_closures
        counts = Counter(str(item.category) for item in items)
        return {
            "closures_count": len(items),
            **{f"{category}_count": counts.get(category.value, 0) for category in RoadEventCategory},
        }


class FloodedRoadNearbyBinarySensor(AustralianDisasterWatchEntity, BinarySensorEntity):
    """Binary sensor that turns on when a flooded road is reported within the perimeter (#29)."""

    _attr_device_class = BinarySensorDeviceClass.SAFETY
    _attr_translation_key = "flooded_road_nearby"

    def __init__(self, coordinator: AustralianDisasterWatchCoordinator) -> None:
        """Initialize flooded road binary sensor."""
        super().__init__(coordinator, "flooded_road_nearby")

    @property
    def available(self) -> bool:
        """Return False while a statewide road feed is down, so an outage is not read as all-clear."""
        return super().available and not self.coordinator.road_feeds_failed

    @property
    def _flooded(self) -> list[Any]:
        return [item for item in self.coordinator.road_closures if item.is_flooding]

    @property
    def is_on(self) -> bool:
        """Return True if any flooded road is reported nearby."""
        return any(item.is_flooding for item in self.coordinator.road_closures)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the flooded road count and the nearest few flooded roads."""
        flooded = sorted(
            self._flooded, key=lambda item: item.distance_km if item.distance_km is not None else float("inf")
        )
        return {
            "flooded_count": len(flooded),
            "nearest": [
                {
                    "road": item.road,
                    "suburb": item.suburb,
                    "status": item.status,
                    "distance_km": item.distance_km,
                    "source": item.source,
                }
                for item in flooded[:5]
            ],
        }


class TotalFireBanBinarySensor(AustralianDisasterWatchEntity, BinarySensorEntity):
    """Total fire ban declared today for the location's fire weather district (#28).

    Unknown (not off) when the district's agency publishes no ban feed (QLD, NT, TAS) or
    the feed could not be read: an unknown ban is never reported as "no ban".
    """

    _attr_device_class = BinarySensorDeviceClass.SAFETY
    _attr_translation_key = "total_fire_ban"

    @property
    def attribution(self) -> str | None:
        """Credit the fire danger and total fire ban sources for this district (#28, #34)."""
        return attribution_for(self.coordinator.fire_service.data_sources) or super().attribution

    def __init__(self, coordinator: AustralianDisasterWatchCoordinator) -> None:
        """Initialize total fire ban binary sensor."""
        super().__init__(coordinator, "total_fire_ban")

    @property
    def is_on(self) -> bool | None:
        """Return True if a total fire ban is declared for today."""
        outlook = self.coordinator.fire_outlook
        if outlook is None:
            return None
        today = outlook.day(local_today(outlook.time_zone))
        return today.total_fire_ban if today else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the district, tomorrow's ban and the ban outlook."""
        outlook = self.coordinator.fire_outlook
        if outlook is None:
            return {}
        today = local_today(outlook.time_zone)
        tomorrow = outlook.day(today + timedelta(days=1))
        return {
            "date": today.isoformat(),
            "district_name": outlook.district_name,
            "district_number": outlook.district_number,
            "tomorrow": tomorrow.total_fire_ban if tomorrow else None,
            "forecast": [
                {"date": day.date.isoformat(), "total_fire_ban": day.total_fire_ban}
                for day in outlook.days
                if day.date >= today
            ],
            "source": outlook.total_fire_ban_source,
        }


class TsunamiWarningBinarySensor(AustralianDisasterWatchEntity, BinarySensorEntity):
    """On while a tsunami watch or warning applies (JATWC, PTWC guidance or a retained tsunami hazard)."""

    _attr_device_class = BinarySensorDeviceClass.SAFETY
    _attr_translation_key = "tsunami_warning"

    def __init__(self, coordinator: AustralianDisasterWatchCoordinator) -> None:
        """Initialize tsunami binary sensor."""
        super().__init__(coordinator, "tsunami_warning")
        # Credit only the sources behind this feed (#34)
        self._attr_attribution = national_feed_attribution(CONF_ENABLE_TSUNAMI)

    @property
    def available(self) -> bool:
        """Return False while the tsunami status is undetermined and no tsunami hazard is in range."""
        return super().available and (self.coordinator.tsunami is not None or bool(self.coordinator.tsunami_hazards))

    @property
    def is_on(self) -> bool:
        """Return True for an active tsunami status or a tsunami hazard in range."""
        status = self.coordinator.tsunami
        return bool(status is not None and status.active) or bool(self.coordinator.tsunami_hazards)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return the threat level, headline and the products checked."""
        status = self.coordinator.tsunami
        if status is None:
            hazards = [h.title for h in self.coordinator.tsunami_hazards]
            return {"tsunami_hazards": hazards} if hazards else {}
        return {
            "threat_level": status.threat_level,
            "headline": status.headline,
            "issued": status.issued.isoformat() if status.issued else None,
            "expires": status.expires.isoformat() if status.expires else None,
            "products": status.products,
            "source": status.source,
            "checked_at": status.checked_at.isoformat() if status.checked_at else None,
            "tsunami_hazards": [h.title for h in self.coordinator.tsunami_hazards],
        }

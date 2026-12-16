---
status: accepted
---

# Use BoM `api.bom.gov.au/apikey/v1` for Weather Warnings with WMO CAP Fallback

`BoMHazardProvider` fetches coordinate-scoped Weather Warnings from `https://api.bom.gov.au/apikey/v1` directly over `BaseHazardProvider`'s HTTP client (using an honest non-browser `User-Agent`), and falls back automatically to the WMO SWIC CAP RSS feed if `apikey/v1` fails or coordinates are unavailable. Other BoM channels (Fire Danger XML, anonymous FTP for tsunami/heatwave/UV, and Water Data Online KiWIS) remain on their official BoM surfaces.

## Context

`DATA_SOURCES.md` previously rejected BoM's legacy app JSON API (`api.weather.bom.gov.au/v1`, which now returns HTTP 403 from AkamaiGHost) and relied solely on WMO SWIC CAP RSS for BoM warnings. Because BoM CAP documents carry AMOC area codes without polygon geometry, WMO CAP can only expose state-wide Weather Warnings while scanning a ~500-item rolling archive. Live verification (matching `bom-weather-api` ADR 0001) confirmed `https://api.bom.gov.au/apikey/v1/warnings/list` serves coordinate-scoped JSON with HTTP 200 to an honest non-browser `User-Agent` (without URLs or `+` that trigger Akamai's HTML 404 block).

## Considered Options

1. **Direct `api.bom.gov.au/apikey/v1` primary + WMO CAP RSS fallback (chosen):** Gives coordinate-scoped warnings and district `area_summary` enrichment (via cached `/warnings/warning/{product_id}` calls) without adding `bom-weather-api` and its transitive `aioftp` dependency, while preserving resilience via WMO CAP if the undocumented API breaks or blocks requests.
2. **Depend on `bom-weather-api`:** Shares client code with `ha-bom-australia`, but pulls in `aioftp` for one REST surface and its `WeatherWarning` model omits `area_summary` / `sub_title` / `locations` and product links needed by `WeatherWarningItem`, the Warnings card, and Assist LLM tools.
3. **Replace WMO CAP RSS completely:** Simpler code, but removes the official syndicated fallback if BoM changes or blocks `apikey/v1`.
4. **Stay on WMO CAP RSS only:** Avoids undocumented endpoints, but leaves users with state-wide Weather Warnings instead of coordinate-scoped warnings.

## Consequences

- `BoMHazardProvider` keeps `apikey/v1` warnings strictly as **Weather Warnings** (`WeatherWarningItem`), preserving the domain boundary that only warnings carrying agency geometry become **Located Hazards** (`CanonicalHazard`, rule #10).
- `WeatherWarningItem` retains its existing 4 fields (`title`, `link`, `locations`, `pub_date`) — no breaking changes to sensor attributes, the Lovelace Warnings card, or Assist LLM outputs.
- Coordinate queries truncate `(lon, lat)` toward zero to 2 decimal places (`ROUND_DOWN`) as enforced by `apikey/v1`; HTML/non-JSON 404 responses (Akamai WAF blocks) are treated as feed errors that trigger WMO fallback rather than empty warning lists.
- `providers/sources.py` registers `bom_api` (`LicenceStatus.RESTRICTED`) alongside `bom_wmo`, and `BoMHazardProvider.data_sources` reports whichever channel served the latest poll; `DATA_SOURCES.md` documents the undocumented-API trade-off.

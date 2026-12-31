# Public And Optional Sources

Last updated: 2026-09-30

## Canonical POI path

Overture Places is the primary bulk POI source after local ingestion into the configured GeoJSON index (`AEGIS_OVERTURE_PLACES_INDEX`). Interactive requests are bounded by bounding box, category, query, and limit. Overpass can be requested as an augmentation source with `augment_overpass=true`; results are normalized and deduplicated through the shared POI model.

Overture Places is the bulk POI path and Overpass provides public bounded augmentation. Overture requires a locally ingested index; when it is not configured, bounded Overpass lookup remains available. Tourism-specific metadata remains a separate optional capability.

Provider health is evaluated independently of catalog declaration. A timeout,
rate limit, malformed payload, or unavailable upstream is reported as a warning
or unavailable source; it is never promoted to a successful empty POI layer.

## Public Sources

### OpenStreetMap And Overpass

Use for POI and amenity discovery through OSM tags.

- No account is required for the default public flow.
- Keep queries bounded by location and radius.
- Respect ODbL attribution and public instance limits.

### Open-Meteo

Use for weather and air-quality forecasts and numeric point elevation.

- No API key is required in the eligible free hosted flow.
- The free hosted service is restricted to non-commercial use; anonymous access
  does not imply commercial-use permission.
- Restricted Open-Meteo capabilities remain disabled unless the deployment
  explicitly sets `AEGIS_ALLOW_RESTRICTED_SOURCES=true` after confirming use
  eligibility.
- Request only required variables.
- `openmeteo_elevation` samples the Open-Meteo Elevation API backed by the
  Copernicus DEM GLO-90 at approximately 90 m resolution.
- Treat elevation as coarse terrain context, not survey-grade or parcel-scale
  measurement.
- Point elevation does not provide slope, aspect, hillshade, terrain profiles,
  or zonal terrain statistics.

### NASA GIBS

Use for satellite imagery and thematic earth-observation layers.

- No API key is required for public WMS or WMTS access.
- Discover live layers from WMS/WMTS XML capabilities through `NASAGIBSProvider`.
- Prefer WMTS render descriptors for tiled MapLibre rendering; use WMS only as fallback.
- Preserve layer time dimensions and default time values in render descriptors.
- Some products are raster-only and not machine-queryable vectors.
- Suomi NPP data stopped on 2026-11-02 and MODIS Terra data in early December 2026. The catalog uses Aqua and NOAA-20 layers for current imagery. `MODIS_Terra_CorrectedReflectance_TrueColor` and `OMPS_Ozone_Total_Column` remain as dated archives; GIBS has no current global total-ozone layer. The retired layer ids are no longer in the catalog, but the tile proxy still serves them so that saved maps keep drawing.
- An undated request to a daily layer that is more than 3 days behind is reported as stopped (an N-day composite: N + 3 days). The live validator fails when a catalog layer offered as `current` has stopped.
- The stable AEGIS `MODIS_Combined_Thermal_Anomalies_Fire` capability maps to the current GIBS provider layer `MODIS_Combined_Thermal_Anomalies_All`; keep the AEGIS id stable for routing and persisted state.

### GTFS Realtime

Use for transit updates, alerts, and vehicle positions.

- Feed-specific credentials are required only when an agency requires them.
- Parse payloads as Protocol Buffers over HTTP.
- Respect agency licensing and freshness rules.

### ESA WorldCover

Use for global land-cover context.

- No API key is required for the current manifest.
- Use the current Terrascope MapProxy WMS endpoint `https://mapproxy.terrascope.be/mapproxy/service` with layer `esa-worldcover-map-10m-2021-v2_map`.
- The legacy `services.terrascope.be/wmts` service was retired in 2026 and must not be used by the runtime manifest.
- Keep ESA and Terrascope attribution visible.

### EEA

Use for EU or EEA environmental noise layers.

- `eea_noise_end2022` serves the END-2022 noise contours through EEA's
  [Noise_exposure_2025 WMS](https://noise.discomap.eea.europa.eu/arcgis/rest/services/noiseStoryMap/Noise_exposure_2025/MapServer)
  (service metadata reports a 2025 data update). The overlay requests Industry,
  Road Transport, Rail Transport, and Aviation groups.
- The [EEA dataset record](https://sdi.eea.europa.eu/catalogue/eea-statistical-data/api/records/853e72e4-4642-47d1-8556-2cc231bd43e0?language=eng)
  identifies the END-2022 reporting round, a 2021 temporal extent, submissions
  through 2024-11-18, and March 2026 publication. No API key is required. The
  record limits use to research and non-profit purposes and excludes nationally
  restricted contours; preserve source attribution and do not infer broader
  usage rights.

### NOAA Radar

Use `noaa_radar` for CONUS precipitation radar context.

- The public NOAA WMS-backed raster service is exposed through an explicit
  bounded `{bbox-epsg-3857}` tile template in the catalog.
- Keep NOAA/NCEP attribution visible and treat coverage as CONUS radar context,
  not a global radar product.

### FEMA NFHL

Use `fema_nfhl_flood_zones` for National Flood Hazard Layer map context.

- The public FEMA MapServer export is exposed through an explicit bounded
  `{bbox-epsg-3857}` raster template in the catalog.
- The current service base is
  `https://hazards.fema.gov/arcgis/rest/services/public/NFHL/MapServer`; the
  browser template uses its bounded `export` operation with NFHL layer `28`.
- The 2026-09-30 deterministic transport matrix tested REST export and WMS
  GetMap for layer `28` through the AEGIS pooled client, fresh httpx clients
  with `trust_env=true` and `trust_env=false`, and native Windows curl. Every
  lane failed before HTTP status, content type, body, or pixels because
  `hazards.fema.gov` is US-egress-restricted (TLS reset from non-US networks).
  The 2026-10-01 remediation routes the FEMA upstream through FEMA's official
  ArcGIS Online relay
  (`https://hazards-fema.maps.arcgis.com/sharing/proxy`, the same relay FEMA's
  own NFHL Viewer uses) with the required `Origin`/`Referer` headers, so the
  AEGIS tile proxy returns layer-28 PNGs from any egress and the overlay
  renders with an accepted `map.render_ack`. Do not replace it with a mirror.
- FEMA NFHL layer `28` is scale-dependent: it only draws at zoom 14 or higher,
  and the map preview presents it at its declared minimum zoom so the rendered
  overlay contains real pixels.
- Keep FEMA attribution visible; authoritative flood-zone interpretation still
  requires FEMA source context and applicable local regulation.

### RainViewer recent observed radar

Use `rainviewer_precipitation_radar` for the latest observed precipitation
radar frame.

- Metadata comes from the official RainViewer public weather-maps endpoint;
  frame paths are provider-supplied opaque `/v2/radar/...` paths and are never
  reconstructed from timestamps.
- AEGIS serves the raster through its same-origin backend tile proxy using
  `/256/{z}/{x}/{y}/2/{smooth}_{snow}.png`, Universal Blue color scheme `2`,
  and maximum zoom `7`.
- The capability is recent observed radar only: no future nowcast, forecast,
  satellite IR, or arbitrary historical-frame claim. Metadata is cached for
  300 seconds, and `© RainViewer` attribution remains visible.
- Public access is best effort and subject to the provider's documented
  rate/availability limits; it is not a guaranteed operational SLA.

### GBIF

Use `gbif_species_occurrences` for bounded biodiversity occurrence context.

- AEGIS requests up to 300 records per interactive page, matching the
  [GBIF occurrence API page limit](https://techdocs.gbif.org/en/openapi/v1/occurrence).
- Interactive results remain a sampled page rather than an exhaustive species
  inventory; use GBIF paging or downloads for larger result sets.
- Preserve contributing-dataset attribution, per-record licences, event dates,
  basis of record, coordinate uncertainty, and data-quality issues.

## Optional Credentialed Sources

### TomTom

Use for optional traffic flow and incident layers; it is no longer a basic basemap source.

- Configure the key through encrypted storage in Settings → Geospatial Access.
- Coverage and refresh cadence vary by region.
- Confirm evaluation and production licensing.

### OpenAQ

Use for air-quality station observations and measurements.

- Configure the key through encrypted storage in Settings → Geospatial Access.
- Send the key with `X-API-Key`.
- Respect rate-limit headers.

### OpenTripMap

Use for tourism-oriented points of interest.

- Configure the key through encrypted storage in Settings → Geospatial Access.
- Keep requests bounded by location and radius.
- If the key is missing, the source should remain unavailable and public alternatives should be preferred.

### Open Charge Map

Use for EV charging station discovery.

- Hosted requests require an API key resolved from encrypted Settings storage;
  raw secret environment variables are not used.
- Prototype local snapshots with `AEGIS_OCM_SNAPSHOT_PATH` for bounded, keyless reads.
- The runtime availability mode is `credential_or_local_source`: without either
  the saved key or an existing snapshot, catalog and native-route availability are
  false with an actionable configuration reason.
- Bound requests by viewport, radius, and result count.
- Cache station metadata and degrade gracefully on stale or empty results.

### NASA Open APIs

Use for NASA API-backed capabilities that are distinct from public GIBS tiles.

- Configure the key through encrypted Settings storage when a capability
  explicitly requires it.
- Public GIBS manifests should keep `auth.type` as `none`.

### Google Maps Platform

Use for policy-compliant commercial Places or geocoding metadata.

- Billing is required.
- Minimize field masks because they affect cost.
- Do not add layers unless the use case complies with Google Maps Platform terms.

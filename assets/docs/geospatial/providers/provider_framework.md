# Provider Framework

Last updated: 2026-12-07

## Provider Adapter Location

Provider adapters live under `app/server/services/geospatial/providers`.

## Implemented Adapters

- `arcgis_rest.py`
- `census.py`
- `eea.py`
- `emsc.py` (European-Mediterranean Seismological Centre earthquake catalog)
- `esa.py`
- `eurostat.py`
- `gbif.py` (species occurrence records)
- `gtfs_realtime.py`
- `gtfs_static.py`
- `fema.py`
- `gdacs.py` (disaster events as reported points, `footprint_basis: reported_point`)
- `jrc.py` (JRC Global Surface Water 1984-2024 occurrence and change tiles; render-only, proxied, zoom 0-13; declares `period_composite`)
- `geoboundaries.py` (gbOpen admin polygons; the GitHub raw geometry link is rewritten to its fixed LFS media host because shared retrieval never follows redirects)
- `local_open_data.py`
- `mobility_database.py`
- `nasa_gibs.py`
- `nasa_firms.py`
- `natural_earth.py`
- `noaa.py`
- `nominatim.py`
- `openaddresses.py`
- `openaq.py`
- `openchargemap.py`
- `openmeteo.py`
- `opentripmap.py`
- `overpass.py`
- `overture.py`
- `ourairports.py`
- `pvgis.py`
- `rainviewer.py`
- `soilgrids.py` (soil properties and coverage descriptors)
- `tomtom.py`
- `usgs.py`
- `wikidata.py` (place facts)
- `windy_webcams.py`

MapLibre style basemap providers such as OpenFreeMap are rendering-only
providers. They do not require a backend adapter; their concrete fetch path is
the public style document consumed by the frontend renderer.

## Response Contract

Adapters return normalized `ProviderResponse` objects with:

- payload
- attribution
- warnings
- stale state
- provider ID
- result status: `ok`, `valid_empty`, or `stale`
- result type: `features`, `raster`, `metadata`, or `unknown`

Adapters that support live layer discovery additionally expose:

- `list_layers(query, limit, refresh)`
- `describe_layer(layer_id, refresh)`

These methods return normalized provider layer descriptors. NASA GIBS parses WMS/WMTS XML capabilities and prefers WMTS render descriptors when a Web Mercator tile matrix set is available, falling back to WMS only when needed.

## Provider Expectations

- Feature providers expose `fetch_features(request)` or an equivalent registry path.
- Cache keys include safe request-shaping parameters such as provider, layer ID, bbox, zoom, time, category, variables, and credential-safe request parameters.
- The Nominatim adapter reuses fresh geocode results for up to one hour, including valid empty results. The conversational resolver has its own search and reverse cache and spaces outgoing requests at least one second apart. Shared deployments must account for the per-application limit in the [OpenStreetMap Foundation public Nominatim policy](https://operations.osmfoundation.org/policies/nominatim/).
- TIGERweb boundary queries request up to 2,000 records. If TIGERweb reports a transfer limit or omits that flag and the result reaches the request cap, boundary and ACS join responses carry a partial status and a coverage warning. `totalResults` counts the returned records. Narrow the request area to support complete geographic counts or aggregations.
- Eurostat's JSON-stat endpoint supplies statistical values independently of NUTS geometry. A live metadata check does not materialize the geometry join required for choropleth rendering.
- Provider results include attribution and source-health metadata when available.
- Feature, location, raster, and dataset metadata is normalized by
  `MapInspectionService` before it enters a map session. The inspection
  contract keeps category-specific fields (measurements, places/assets,
  hazards, transit/cameras, and statistical results) bounded and allowlisted;
  only spatially associated data becomes a feature or scoped point inspection.
  Raster metadata stays at overlay level and non-spatial metadata opens in the
  details panel. Unsafe links and oversized/non-scalar values are omitted.
- 401, 403, 429, timeout, malformed, empty, and stale-cache states are surfaced with stable semantics without leaking credentials. A valid empty result is emitted only after a successful semantic response; provider failures must not be converted into empty feature collections.
- Shared HTTP retrieval does not follow redirects, bounds response bodies to the configured maximum, preserves `Retry-After` on rate-limit errors, and treats deterministic 4xx responses as non-retryable.
- Hazard providers include legends and freshness labels where applicable.
- A raster that summarises a whole period (rather than one dated frame) sets `coverage.period_composite: true` and its own `temporal_scope_satisfied` from the requested window's overlap with that period; it is then not reported as a single frame of a multi-day window.
- Local open-data camera and dataset sources are selected by configured source IDs in `LOCAL_OPEN_DATA_SOURCES`; callers cannot supply arbitrary URLs, and private-network targets are rejected.
- Mobility Database discovery reads a local CSV snapshot and refreshes it from the public catalog only when the snapshot is missing or explicitly requested; each feed's authentication and license metadata is preserved.
- Provider adapters must not return credentials, credential-bearing URLs, or raw capability XML to frontend API responses.
- The provider registry and the live smoke matrix must remain one-to-one. A
  provider is not exposed as an adapter until it has a real normalized fetch
  path; metadata-only placeholders are not registered.

## Dataset Processing Boundary

Downloaded datasets are processed by `app/server/services/geospatial/ingestion.py`. The default runtime handles CSV point data and GeoJSON feature collections. Heavy GIS formats remain optional.

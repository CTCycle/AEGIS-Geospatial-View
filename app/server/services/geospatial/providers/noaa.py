from __future__ import annotations

import asyncio
import json
import math
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode, urlsplit

from shapely import to_geojson
from shapely.geometry import shape

from server.services.geospatial.normalizers import float_or_none
from server.common.typing import is_json_array, is_json_object, json_array, json_object

from server.services.geospatial.cache import CacheLookupStatus, GeospatialCache
from server.services.geospatial.providers.base import (
    GeospatialProvider,
    ProviderError,
    ProviderInvalidQueryError,
    ProviderMalformedPayloadError,
    ProviderRequest,
    ProviderResponse,
    ProviderUnavailableError,
)
from server.services.geospatial.providers.http import (
    JsonFetcher,
    call_json_fetcher,
    fetch_json_url,
)
from server.services.geospatial.spatial_constraints import geodesic_distance_m

# NWS answers alerts per point or per state and marine area, never per box. A small
# box is sampled on a grid of points (corners included) with this spacing and at
# most this many points per axis; a larger one is asked by the state and marine
# areas found at those points.
ALERT_GRID_SPACING_DEGREES = 0.5
ALERT_GRID_MAX_AXIS_POINTS = 6
# Wider gaps between the points can step over a whole state.
ALERT_AREA_MAX_SPACING_DEGREES = 3.0
ALERT_REQUEST_CONCURRENCY = 16
# Zone outlines follow the coastline in full detail, up to megabytes each.
ALERT_ZONE_TOLERANCE_DEGREES = 0.01
# Many outlines come faster from NOAA's map server, which returns them together;
# the alerts API answers for one zone at a time.
ALERT_ZONE_BULK_THRESHOLD = 10
ALERT_ZONE_BULK_CHUNK = 100
ALERT_ZONE_MAP_URL = (
    "https://mapservices.weather.noaa.gov/static/rest/services/"
    "nws_reference_maps/nws_reference_map/MapServer"
)
ALERT_FORECAST_ZONE_URL = re.compile(r"/zones/forecast/([A-Z]{2})Z(\d{3})$")
ALERT_MARINE_AREAS = frozenset(
    {"AM", "AN", "GM", "LC", "LE", "LH", "LM", "LO", "LS"}
    | {"PH", "PK", "PM", "PS", "PZ", "SL"}
)
ALERT_COVERAGE_MESSAGE = (
    "NWS alerts cover the United States and its marine areas only; "
    "the requested area is outside that coverage."
)
NWS_HEADERS = {"User-Agent": "AEGIS-Geospatial-View/1.0"}
# Extent of the CONUS reflectivity mosaic (west, south, east, north).
RADAR_COVERAGE_BBOX = (-130.0, 20.0, -60.0, 55.0)
COOPS_REQUEST_CONCURRENCY = 8
COOPS_DEFAULT_STATION_LIMIT = 25
COOPS_MAX_RANGE_DAYS = 31
# Tidal stations use MLLW; Great Lakes stations only offer IGLD, and a few have
# no datum but their own station datum.
COOPS_DATUM_FALLBACKS = ("MLLW", "IGLD", "STND")


###############################################################################
class NOAAProvider(GeospatialProvider):
    provider_id = "noaa"

    ALERT_ZONE_CACHE_TTL_SECONDS = 86_400
    ALERT_ZONE_CACHE_STALE_SECONDS = 86_400
    MAX_ALERT_ZONE_LOOKUPS = 200

    COOPS_STATIONS_URL = (
        "https://api.tidesandcurrents.noaa.gov/mdapi/prod/webapi/"
        "stations.json?type=waterlevels"
    )
    COOPS_DATA_URL = "https://api.tidesandcurrents.noaa.gov/api/prod/datagetter"

    # -------------------------------------------------------------------------
    def __init__(
        self,
        *,
        fetcher: JsonFetcher | None = None,
        cache: GeospatialCache | None = None,
        station_cache_ttl_seconds: int = 86_400,
        station_stale_while_revalidate_seconds: int = 86_400,
    ) -> None:
        self.fetcher = fetcher or fetch_json_url
        self.cache = cache or GeospatialCache()
        self.station_cache_ttl_seconds = station_cache_ttl_seconds
        self.station_stale_while_revalidate_seconds = (
            station_stale_while_revalidate_seconds
        )

    # -------------------------------------------------------------------------
    async def fetch(self, request: ProviderRequest) -> ProviderResponse:
        if request.capability_id == "noaa_coops_water_levels":
            return await self._coops_water_levels(request)
        if request.capability_id == "noaa_radar":
            return self._radar_tiles(request)
        return await self._weather_alerts(request)

    # -------------------------------------------------------------------------
    async def _weather_alerts(self, request: ProviderRequest) -> ProviderResponse:
        # Update messages are still-active alerts; message_type=alert would drop them.
        features_url = (
            f"https://api.weather.gov/alerts/active?{urlencode({'status': 'actual'})}"
        )
        points = _alert_sample_points(request.bbox)
        if request.params.get("live"):
            if request.bbox is not None and _alert_grid_is_coarse(request.bbox):
                points.extend(_request_centre(request))
                payload = await self._load_area_alerts(features_url, points)
                west, south, east, north = request.bbox
                reach = max((east - west) % 360.0 or 360.0, north - south)
                sampled = (
                    reach / (ALERT_GRID_MAX_AXIS_POINTS - 1)
                    > ALERT_AREA_MAX_SPACING_DEGREES
                )
            else:
                payload = await self._load_alerts(features_url, points)
                sampled = False
            zone_geometries, zone_warnings = await self._load_alert_zone_geometries(
                payload
            )
            features = _normalize_noaa_alerts(
                payload,
                zone_geometries=zone_geometries,
            )
            unresolved_geometry_count = sum(
                1
                for feature in features
                if not _valid_noaa_geometry(feature.get("geometry"))
            )
            warnings = list(zone_warnings)
            if sampled:
                warnings.append(
                    "NWS cannot filter alerts by box, so the states and marine areas "
                    f"of this large area were found at {len(points)} sample points; "
                    "alerts of one between the points may be missing."
                )
            if unresolved_geometry_count:
                warnings.append(
                    f"{unresolved_geometry_count} NOAA alert(s) did not include a "
                    "usable alert or affected-zone boundary and remain data-only."
                )
            partial = bool(warnings)
            return ProviderResponse(
                capability_id=request.capability_id,
                provider_id=self.provider_id,
                payload={
                    "renderingMode": "geojson",
                    "features": features,
                    "totalResults": len(features),
                    "format": "geojson",
                    "legend": {"type": "alert-severity", "label": "NWS alert severity"},
                    "freshnessLabel": "NOAA active alerts feed",
                },
                attribution=["NOAA National Weather Service"],
                warnings=warnings,
                result_status=(
                    "valid_empty" if not features else "partial" if partial else "ok"
                ),
                result_type="features",
                partial=partial,
                coverage={"truncated": sampled},
            )
        return ProviderResponse(
            capability_id=request.capability_id,
            provider_id=self.provider_id,
            payload={
                "renderingMode": "geojson",
                "featuresUrl": features_url,
                "format": "geojson",
                "legend": {"type": "alert-severity", "label": "NWS alert severity"},
                "freshnessLabel": "NOAA active alerts feed",
            },
            attribution=["NOAA National Weather Service"],
            result_type="metadata",
        )

    # -------------------------------------------------------------------------
    async def _load_alerts(
        self, features_url: str, points: list[tuple[float, float]]
    ) -> dict[str, object]:
        """Fetch active alerts nationwide, or merged over the sampled points."""

        if not points:
            return json_object(
                await call_json_fetcher(self.fetcher, features_url, NWS_HEADERS)
            )
        gate = asyncio.Semaphore(ALERT_REQUEST_CONCURRENCY)

        async def one(latitude: float, longitude: float) -> object | None:
            async with gate:
                try:
                    return await call_json_fetcher(
                        self.fetcher,
                        f"{features_url}&point={latitude:.4f},{longitude:.4f}",
                        NWS_HEADERS,
                    )
                except ProviderInvalidQueryError:
                    # NWS rejects points outside its US and marine coverage.
                    return None

        collections = await asyncio.gather(*(one(lat, lon) for lat, lon in points))
        answered = [item for item in collections if item is not None]
        if not answered:
            raise ProviderInvalidQueryError(ALERT_COVERAGE_MESSAGE)
        merged: dict[str, object] = {}
        for collection in answered:
            raw_features = json_object(collection).get("features")
            for item in json_array(raw_features) if is_json_array(raw_features) else []:
                alert = json_object(item)
                merged.setdefault(str(alert.get("id")), alert)
        return {"type": "FeatureCollection", "features": list(merged.values())}

    # -------------------------------------------------------------------------
    async def _load_area_alerts(
        self, features_url: str, points: list[tuple[float, float]]
    ) -> dict[str, object]:
        """Fetch the active alerts of every state and marine area at the points."""

        gate = asyncio.Semaphore(ALERT_REQUEST_CONCURRENCY)

        async def areas_at(latitude: float, longitude: float) -> set[str]:
            cache_key = f"noaa:alert-areas:v1:{latitude:.4f},{longitude:.4f}"
            cached = self.cache.get(cache_key)
            if cached.status == CacheLookupStatus.HIT and is_json_array(cached.value):
                return {str(area) for area in cached.value}
            url = (
                "https://api.weather.gov/zones?type=forecast&include_geometry=false"
                f"&point={latitude:.4f},{longitude:.4f}"
            )
            async with gate:
                try:
                    payload = await call_json_fetcher(self.fetcher, url, NWS_HEADERS)
                except ProviderInvalidQueryError:
                    return set()
            areas = {
                # A zone id starts with its area: AKZ846, PKZ766.
                str(json_object(json_object(zone).get("properties")).get("id"))[:2]
                for zone in json_array(json_object(payload).get("features"))
            }
            self.cache.set(
                cache_key,
                sorted(areas),
                ttl_seconds=self.ALERT_ZONE_CACHE_TTL_SECONDS,
                stale_while_revalidate_seconds=0,
            )
            return areas

        found = await asyncio.gather(*(areas_at(lat, lon) for lat, lon in points))
        areas = sorted(set[str]().union(*found))
        if not areas:
            raise ProviderInvalidQueryError(ALERT_COVERAGE_MESSAGE)
        return json_object(
            await call_json_fetcher(
                self.fetcher,
                f"{features_url}&area={','.join(areas)}",
                NWS_HEADERS,
            )
        )

    # -------------------------------------------------------------------------
    def _zone_is_cached(self, zone_url: str) -> bool:
        return (
            self.cache.get(f"noaa:alert-zone:v2:{zone_url}").status
            != CacheLookupStatus.MISS
        )

    # -------------------------------------------------------------------------
    async def _cache_zones_in_bulk(self, zone_urls: list[str]) -> None:
        """Cache many forecast-zone outlines with a few map-server requests.

        Best effort: a zone it does not return is looked up on its own.
        """

        pending: dict[bool, dict[str, str]] = {False: {}, True: {}}
        for zone_url in zone_urls:
            match = ALERT_FORECAST_ZONE_URL.search(zone_url)
            if match is None or self._zone_is_cached(zone_url):
                continue
            area, number = match.groups()
            marine = area in ALERT_MARINE_AREAS
            # The land layer names a zone CA006, the marine layer PZZ530.
            zone_id = f"{area}Z{number}" if marine else f"{area}{number}"
            pending[marine][zone_id] = zone_url
        if sum(map(len, pending.values())) <= ALERT_ZONE_BULK_THRESHOLD:
            return

        async def load(layer: int, field: str, zones: dict[str, str]) -> None:
            listed = ",".join(f"'{zone_id}'" for zone_id in zones)
            query = urlencode(
                {
                    "where": f"{field} IN ({listed})",
                    "outFields": field,
                    "outSR": 4326,
                    "maxAllowableOffset": ALERT_ZONE_TOLERANCE_DEGREES,
                    "geometryPrecision": 4,
                    "f": "geojson",
                }
            )
            try:
                payload = await call_json_fetcher(
                    self.fetcher,
                    f"{ALERT_ZONE_MAP_URL}/{layer}/query?{query}",
                    NWS_HEADERS,
                )
            except Exception:
                return
            # A zone split into several records needs every part.
            parts: dict[str, list[dict[str, object]]] = {}
            for item in json_array(json_object(payload).get("features")):
                zone_id = str(
                    json_object(json_object(item).get("properties")).get(field)
                )
                outline = _normalize_noaa_zone_geometry(item)
                if zone_id in zones and outline is not None:
                    parts.setdefault(zone_id, []).append(outline)
            for zone_id, outlines in parts.items():
                geometry = _combine_noaa_geometries(outlines)
                if geometry is not None:
                    self.cache.set(
                        f"noaa:alert-zone:v2:{zones[zone_id]}",
                        geometry,
                        ttl_seconds=self.ALERT_ZONE_CACHE_TTL_SECONDS,
                        stale_while_revalidate_seconds=self.ALERT_ZONE_CACHE_STALE_SECONDS,
                    )

        requests = [
            load(layer, field, dict(ids[start : start + ALERT_ZONE_BULK_CHUNK]))
            for marine, layer, field in ((False, 8, "state_zone"), (True, 5, "id"))
            if (ids := list(pending[marine].items()))
            for start in range(0, len(ids), ALERT_ZONE_BULK_CHUNK)
        ]
        await asyncio.gather(*requests)

    # -------------------------------------------------------------------------
    async def _load_alert_zone(
        self, zone_url: str
    ) -> tuple[str, dict[str, object] | None, bool]:
        cache_key = f"noaa:alert-zone:v2:{zone_url}"
        cached = self.cache.get(cache_key)
        if cached.status in {CacheLookupStatus.HIT, CacheLookupStatus.STALE}:
            cached_geometry = cached.value
            return (
                zone_url,
                cached_geometry if _valid_noaa_geometry(cached_geometry) else None,
                False,
            )
        try:
            zone_payload = await call_json_fetcher(self.fetcher, zone_url, NWS_HEADERS)
            geometry = _normalize_noaa_zone_geometry(zone_payload)
        except Exception:
            return zone_url, None, True
        if geometry is None:
            return zone_url, None, True
        self.cache.set(
            cache_key,
            geometry,
            ttl_seconds=self.ALERT_ZONE_CACHE_TTL_SECONDS,
            stale_while_revalidate_seconds=self.ALERT_ZONE_CACHE_STALE_SECONDS,
        )
        return zone_url, geometry, False

    # -------------------------------------------------------------------------
    async def _load_alert_zone_geometries(
        self, payload: object
    ) -> tuple[dict[str, dict[str, object]], list[str]]:
        """Resolve missing alert geometries from official NWS forecast zones.

        Some NWS products, including Air Quality Alerts, legitimately omit an
        alert polygon while still declaring their affected forecast zones.
        The zone links are provider-owned URLs, so resolving them server-side
        preserves the alert as data and gives the browser a real GeoJSON
        boundary without trusting model-supplied geometry or external URLs.
        """

        raw_features = payload.get("features") if is_json_object(payload) else None
        if not is_json_array(raw_features):
            return {}, []

        zone_urls: set[str] = set()
        for raw_feature in raw_features:
            if not is_json_object(raw_feature):
                continue
            if _normalize_noaa_geometry(raw_feature.get("geometry")) is not None:
                continue
            zone_urls.update(
                _noaa_alert_zone_urls(json_object(raw_feature.get("properties")))
            )
        ordered_urls = sorted(zone_urls)
        warnings: list[str] = []
        await self._cache_zones_in_bulk(ordered_urls)
        single = [url for url in ordered_urls if not self._zone_is_cached(url)]
        if len(single) > self.MAX_ALERT_ZONE_LOOKUPS:
            warnings.append(
                "NOAA returned more affected zones than the bounded alert "
                f"geometry lookup limit ({self.MAX_ALERT_ZONE_LOOKUPS}); "
                "the remaining zones were not requested."
            )
            skipped = set(single[self.MAX_ALERT_ZONE_LOOKUPS :])
            ordered_urls = [url for url in ordered_urls if url not in skipped]

        gate = asyncio.Semaphore(ALERT_REQUEST_CONCURRENCY)

        async def load(url: str) -> tuple[str, dict[str, object] | None, bool]:
            async with gate:
                return await self._load_alert_zone(url)

        results = await asyncio.gather(*(load(url) for url in ordered_urls))
        geometries: dict[str, dict[str, object]] = {}
        failures = 0
        for zone_url, geometry, failed in results:
            if geometry is not None:
                geometries[zone_url] = geometry
            if failed:
                failures += 1
        if failures:
            warnings.append(
                f"NOAA affected-zone geometry lookup failed for {failures} "
                "official zone(s); the alert result may be partially renderable."
            )
        return geometries, warnings

    # -------------------------------------------------------------------------
    def _radar_tiles(self, request: ProviderRequest) -> ProviderResponse:
        if request.bbox is not None and not _bbox_intersects(
            request.bbox, RADAR_COVERAGE_BBOX
        ):
            raise ProviderInvalidQueryError(
                "NOAA radar covers the contiguous United States only; the requested "
                "area is outside it."
            )
        return ProviderResponse(
            capability_id=request.capability_id,
            provider_id=self.provider_id,
            payload={
                "renderingMode": "raster-tile",
                "tileUrl": "https://opengeo.ncep.noaa.gov/geoserver/conus/conus_bref_qcd/ows?service=WMS&version=1.3.0&request=GetMap&layers=conus_bref_qcd&styles=&format=image/png&transparent=true&width=256&height=256&crs=EPSG:3857&bbox={bbox-epsg-3857}",
                "format": "wms",
                "legend": {"type": "radar-reflectivity", "label": "Radar reflectivity"},
                "freshnessLabel": "NOAA/NCEP radar layer",
            },
            attribution=["NOAA/NCEP nowCOAST"],
            result_type="raster",
        )

    # -------------------------------------------------------------------------
    async def _coops_water_levels(self, request: ProviderRequest) -> ProviderResponse:
        if not request.params.get("live"):
            return ProviderResponse(
                capability_id=request.capability_id,
                provider_id=self.provider_id,
                payload={
                    "renderingMode": "clustered-points",
                    "status": "server-side-only",
                    "message": "NOAA station discovery and observations are fetched by the server.",
                    "format": "json",
                    "legend": {"type": "water-level", "label": "Observed water level"},
                    "freshnessLabel": "NOAA CO-OPS water-level observations",
                },
                attribution=["NOAA CO-OPS"],
                result_type="metadata",
            )

        stations, station_stale, station_warnings = await self._load_coops_stations()
        selected, station_truncated = _select_coops_stations(stations, request)
        query = _coops_query(request)
        explicit_datum = request.params.get("datum")
        gate = asyncio.Semaphore(COOPS_REQUEST_CONCURRENCY)

        async def observe(station: dict[str, object]) -> dict[str, object] | None:
            async with gate:
                return await self._coops_observation(
                    station, query, [str(explicit_datum)] if explicit_datum else None
                )

        outcomes = await asyncio.gather(
            *(observe(station) for station in selected), return_exceptions=True
        )
        features: list[dict[str, object]] = []
        warnings = list(station_warnings)
        errors: list[ProviderError] = []
        for station, outcome in zip(selected, outcomes, strict=True):
            if isinstance(outcome, ProviderError):
                # One station that rejects the query must not discard the others.
                errors.append(outcome)
                warnings.append(f"NOAA station '{station['id']}' failed: {outcome}")
            elif isinstance(outcome, BaseException):
                raise outcome
            elif outcome is None:
                warnings.append(
                    f"NOAA station '{station['id']}' returned no water level."
                )
            else:
                features.append(outcome)
        if errors and not features and len(errors) == len(selected):
            raise errors[0]
        if station_truncated:
            warnings.append(
                f"Only the {len(selected)} nearest stations of the area were read; "
                "narrow the area for the others."
            )

        return ProviderResponse(
            capability_id=request.capability_id,
            provider_id=self.provider_id,
            payload={
                "renderingMode": "clustered-points",
                "features": features,
                "totalResults": len(features),
                "format": "json",
                "stationCount": len(selected),
                "legend": {"type": "water-level", "label": "Observed water level"},
                "freshnessLabel": "NOAA CO-OPS water-level observations",
            },
            attribution=["NOAA CO-OPS"],
            warnings=warnings,
            stale=station_stale,
            result_status="stale"
            if station_stale
            else "valid_empty"
            if not features
            else "ok",
            result_type="features",
            coverage={"truncated": station_truncated},
        )

    # -------------------------------------------------------------------------
    async def _coops_observation(
        self,
        station: dict[str, object],
        query: dict[str, str],
        datums: list[str] | None,
    ) -> dict[str, object] | None:
        """Latest observation of one station, trying fallback datums if unset."""

        candidates = datums or list(COOPS_DATUM_FALLBACKS)
        for index, datum in enumerate(candidates):
            station_query = {**query, "datum": datum}
            url = f"{self.COOPS_DATA_URL}?{urlencode({**station_query, 'station': str(station['id'])})}"
            try:
                payload = await call_json_fetcher(
                    self.fetcher, url, {"User-Agent": "AEGIS-Geospatial-View/1.0"}
                )
                return _normalize_coops_observation(payload, station, station_query)
            except ProviderInvalidQueryError:
                if index == len(candidates) - 1:
                    raise
        return None

    # -------------------------------------------------------------------------
    async def _load_coops_stations(
        self,
    ) -> tuple[list[dict[str, object]], bool, list[str]]:
        cache_key = "noaa:coops:waterlevel-stations:v1"
        cached = self.cache.get(cache_key)
        if cached.status == CacheLookupStatus.HIT and is_json_array(cached.value):
            return [json_object(item) for item in json_array(cached.value)], False, []
        try:
            payload = await call_json_fetcher(
                self.fetcher,
                self.COOPS_STATIONS_URL,
                {"User-Agent": "AEGIS-Geospatial-View/1.0"},
            )
            stations = _normalize_coops_stations(payload)
            self.cache.set(
                cache_key,
                stations,
                ttl_seconds=self.station_cache_ttl_seconds,
                stale_while_revalidate_seconds=self.station_stale_while_revalidate_seconds,
            )
            return stations, False, []
        except ProviderError:
            if cached.status == CacheLookupStatus.STALE and is_json_array(cached.value):
                return (
                    [json_object(item) for item in json_array(cached.value)],
                    True,
                    [
                        "NOAA station metadata refresh failed; using stale station metadata."
                    ],
                )
            raise


###############################################################################
def _coops_query(request: ProviderRequest) -> dict[str, str]:
    query = {
        "product": "water_level",
        "datum": str(request.params.get("datum") or COOPS_DATUM_FALLBACKS[0]),
        "time_zone": str(request.params.get("time_zone") or "gmt"),
        "units": str(request.params.get("units") or "metric"),
        "format": "json",
        "application": "AEGIS-Geospatial-View",
    }
    if request.time is None:
        return {**query, "date": "latest"}
    start = request.time if request.time.tzinfo else request.time.replace(tzinfo=UTC)
    end_value = request.params.get("end_time_iso")
    try:
        end = (
            datetime.fromisoformat(str(end_value).replace("Z", "+00:00"))
            if end_value
            else datetime.now(UTC)
        )
    except ValueError as exc:
        raise ProviderInvalidQueryError("The end time must be ISO-8601.") from exc
    end = end if end.tzinfo else end.replace(tzinfo=UTC)
    if end <= start:
        raise ProviderInvalidQueryError("The end time must follow the start time.")
    if end - start > timedelta(days=COOPS_MAX_RANGE_DAYS):
        raise ProviderInvalidQueryError(
            f"NOAA water levels are limited to {COOPS_MAX_RANGE_DAYS} days per request."
        )
    # The newest observation inside the range is reported.
    return {
        **query,
        "begin_date": start.astimezone(UTC).strftime("%Y%m%d %H:%M"),
        "end_date": end.astimezone(UTC).strftime("%Y%m%d %H:%M"),
    }


###############################################################################
def _normalize_coops_stations(payload: object) -> list[dict[str, object]]:
    if not is_json_object(payload) or not is_json_array(payload.get("stations")):
        raise ProviderMalformedPayloadError(
            "NOAA CO-OPS station metadata must contain a stations array."
        )
    stations: list[dict[str, object]] = []
    for raw_station in json_array(payload.get("stations")):
        station = json_object(raw_station)
        station_id = str(station.get("id") or "").strip()
        latitude = float_or_none(
            station.get("lat")
            if station.get("lat") is not None
            else station.get("latitude")
        )
        longitude = float_or_none(
            station.get("lng")
            if station.get("lng") is not None
            else station.get("lon")
            if station.get("lon") is not None
            else station.get("longitude")
        )
        if not station_id or latitude is None or longitude is None:
            continue
        if not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
            continue
        stations.append(
            {
                "id": station_id,
                "name": station.get("name") or station_id,
                "latitude": latitude,
                "longitude": longitude,
                "state": station.get("state"),
                "timezone": station.get("timezone"),
            }
        )
    return stations


###############################################################################
def _select_coops_stations(
    stations: list[dict[str, object]], request: ProviderRequest
) -> tuple[list[dict[str, object]], bool]:
    """Stations of the requested area, nearest first, and whether they were capped."""

    latitude = float_or_none(request.params.get("latitude"))
    longitude = float_or_none(request.params.get("longitude"))
    origin = (
        (latitude, longitude)
        if latitude is not None and longitude is not None
        else None
    )
    if request.bbox is not None:
        west, south, east, north = request.bbox
        matched = [
            station
            for station in stations
            if _station_in_bbox(station, west=west, south=south, east=east, north=north)
        ]
        if origin is None:
            reach = east + 360.0 if west > east else east
            origin = ((south + north) / 2, ((west + reach) / 2 + 180.0) % 360.0 - 180.0)
    elif origin is not None and (
        radius_m := float_or_none(request.params.get("radius_m"))
    ):
        matched = [
            station
            for station in stations
            if _station_distance_m(station, *origin) <= radius_m
        ]
    else:
        raise ProviderInvalidQueryError(
            "NOAA CO-OPS water levels need an area (bbox) or a location with a radius."
        )
    matched.sort(key=lambda station: _station_distance_m(station, *origin))
    limit = max(
        1,
        min(
            int(request.params.get("station_limit") or COOPS_DEFAULT_STATION_LIMIT), 100
        ),
    )
    return matched[:limit], len(matched) > limit


###############################################################################
def _station_distance_m(
    station: dict[str, object], latitude: float, longitude: float
) -> float:
    station_latitude = float_or_none(station.get("latitude"))
    station_longitude = float_or_none(station.get("longitude"))
    if station_latitude is None or station_longitude is None:
        return math.inf
    return geodesic_distance_m(latitude, longitude, station_latitude, station_longitude)


###############################################################################
def _normalize_coops_observation(
    payload: object,
    station: dict[str, object],
    query: dict[str, str],
) -> dict[str, object] | None:
    if not is_json_object(payload):
        raise ProviderMalformedPayloadError(
            "NOAA CO-OPS observation must be an object."
        )
    error = json_object(payload.get("error"))
    if error:
        message = str(error.get("message") or "")
        if "no data" in message.casefold():
            return None
        raise ProviderInvalidQueryError(
            f"NOAA CO-OPS rejected the observation request: {message}".rstrip(": ")
        )
    raw_data = payload.get("data")
    if not is_json_array(raw_data):
        raise ProviderMalformedPayloadError(
            "NOAA CO-OPS observation is missing a data array."
        )
    for raw_item in reversed(json_array(raw_data)):
        item = json_object(raw_item)
        value = float_or_none(
            item.get("v") if item.get("v") is not None else item.get("value")
        )
        timestamp = item.get("t") or item.get("time")
        if value is None or not isinstance(timestamp, str) or not timestamp.strip():
            continue
        return {
            "id": station["id"],
            "name": station["name"],
            "category": "water_level",
            "latitude": station["latitude"],
            "longitude": station["longitude"],
            "value": value,
            "timestamp": timestamp,
            "metadata": {
                "unit": "meters" if query["units"] == "metric" else "feet",
                "datum": query["datum"],
                "time_zone": query["time_zone"],
                "quality": item.get("q"),
                "station": station["id"],
                "state": station.get("state"),
            },
        }
    return None


###############################################################################
def _station_in_bbox(
    station: dict[str, object],
    *,
    west: float,
    south: float,
    east: float,
    north: float,
) -> bool:
    latitude = station.get("latitude")
    longitude = station.get("longitude")
    if not isinstance(latitude, int | float) or not isinstance(longitude, int | float):
        return False
    # A west edge east of the east edge is a box across the antimeridian.
    in_longitude = (
        west <= longitude <= east
        if west <= east
        else longitude >= west or longitude <= east
    )
    return south <= latitude <= north and in_longitude


###############################################################################
def _bbox_intersects(
    first: tuple[float, float, float, float], second: tuple[float, float, float, float]
) -> bool:
    return (
        first[0] <= second[2]
        and first[2] >= second[0]
        and first[1] <= second[3]
        and first[3] >= second[1]
    )


###############################################################################
def _alert_grid_is_coarse(
    bbox: tuple[float, float, float, float] | None,
) -> bool:
    """Whether the box is wider than the sample grid can cover at full spacing."""

    if bbox is None:
        return False
    west, south, east, north = bbox
    reach = (east + 360.0 if west > east else east) - west
    limit = ALERT_GRID_SPACING_DEGREES * (ALERT_GRID_MAX_AXIS_POINTS - 1)
    return reach > limit or north - south > limit


###############################################################################
def _request_centre(request: ProviderRequest) -> list[tuple[float, float]]:
    """The resolved place itself, which a world-wide box hardly samples."""

    latitude, longitude = (
        request.params.get("latitude"),
        request.params.get("longitude"),
    )
    if isinstance(latitude, (int, float)) and isinstance(longitude, (int, float)):
        return [(float(latitude), float(longitude))]
    return []


###############################################################################
def _alert_sample_points(
    bbox: tuple[float, float, float, float] | None,
) -> list[tuple[float, float]]:
    """Grid of (latitude, longitude) points covering a box, wrapped at +-180."""

    if bbox is None:
        return []
    west, south, east, north = bbox
    if west > east:
        east += 360.0

    def axis(low: float, high: float) -> list[float]:
        span = high - low
        if span <= 0.05:
            return [(low + high) / 2]
        count = min(
            ALERT_GRID_MAX_AXIS_POINTS, math.ceil(span / ALERT_GRID_SPACING_DEGREES) + 1
        )
        return [low + span * index / (count - 1) for index in range(count)]

    return [
        (max(-90.0, min(90.0, latitude)), (longitude + 180.0) % 360.0 - 180.0)
        for latitude in axis(south, north)
        for longitude in axis(west, east)
    ]


###############################################################################
def _normalize_noaa_alerts(
    payload: object,
    *,
    zone_geometries: dict[str, dict[str, object]] | None = None,
) -> list[dict[str, object]]:
    if not is_json_object(payload):
        raise ProviderUnavailableError("NOAA alert payload must be a GeoJSON object.")
    raw_features = payload.get("features")
    if not is_json_array(raw_features):
        raise ProviderUnavailableError("NOAA alert payload is missing features.")
    features: list[dict[str, object]] = []
    for item in raw_features:
        if not is_json_object(item):
            continue
        properties = json_object(item.get("properties"))
        geometry = _normalize_noaa_geometry(item.get("geometry"))
        geometry_source = "alert" if geometry is not None else "unresolved"
        zone_urls = _noaa_alert_zone_urls(properties)
        if geometry is None and zone_geometries:
            geometry = _combine_noaa_geometries(
                [
                    zone_geometries[zone_url]
                    for zone_url in zone_urls
                    if zone_url in zone_geometries
                ]
            )
            if geometry is not None:
                geometry_source = "affected_zones"
        features.append(
            {
                "id": str(item.get("id") or properties.get("id") or ""),
                "name": properties.get("event") or properties.get("headline"),
                "category": "weather_alert",
                "severity": properties.get("severity"),
                "certainty": properties.get("certainty"),
                "urgency": properties.get("urgency"),
                "areaDescription": properties.get("areaDesc"),
                "effective": properties.get("effective"),
                "expires": properties.get("expires"),
                "geometry": geometry,
                "metadata": {
                    "sender": properties.get("senderName"),
                    "instruction": properties.get("instruction"),
                    "description": properties.get("description"),
                    "geometrySource": geometry_source,
                    "affectedZoneCount": len(zone_urls),
                },
            }
        )
    return features


###############################################################################
def _noaa_alert_zone_urls(properties: dict[str, object]) -> list[str]:
    """Return only canonical NWS forecast-zone URLs from an alert."""

    candidates: list[object] = []
    affected_zones = properties.get("affectedZones")
    if is_json_array(affected_zones):
        candidates.extend(affected_zones)
    geocode = json_object(properties.get("geocode"))
    ugc = geocode.get("UGC")
    if is_json_array(ugc):
        candidates.extend(
            f"https://api.weather.gov/zones/forecast/{zone_id}"
            for zone_id in ugc
            if isinstance(zone_id, str)
        )

    urls: list[str] = []
    for candidate in candidates:
        if not isinstance(candidate, str):
            continue
        parsed = urlsplit(candidate.strip())
        if (
            parsed.scheme.casefold() != "https"
            or parsed.netloc.casefold() != "api.weather.gov"
            or not parsed.path.casefold().startswith("/zones/forecast/")
        ):
            continue
        zone_id = parsed.path.rsplit("/", 1)[-1].strip().upper()
        if len(zone_id) != 6 or not zone_id[:3].isalpha() or not zone_id[3:].isdigit():
            continue
        urls.append(f"https://api.weather.gov/zones/forecast/{zone_id}")
    return list(dict.fromkeys(urls))


###############################################################################
def _normalize_noaa_zone_geometry(payload: object) -> dict[str, object] | None:
    if not is_json_object(payload):
        return None
    geometry = _normalize_noaa_geometry(payload.get("geometry"))
    if geometry is None:
        return None
    outline = shape(geometry).simplify(ALERT_ZONE_TOLERANCE_DEGREES)
    return (
        geometry if outline.is_empty else json_object(json.loads(to_geojson(outline)))
    )


###############################################################################
def _normalize_noaa_geometry(value: object) -> dict[str, object] | None:
    geometry = json_object(value)
    return geometry if _valid_noaa_geometry(geometry) else None


###############################################################################
def _combine_noaa_geometries(
    geometries: list[dict[str, object]],
) -> dict[str, object] | None:
    usable = [geometry for geometry in geometries if _valid_noaa_geometry(geometry)]
    if not usable:
        return None
    if len(usable) == 1:
        return usable[0]
    return {"type": "GeometryCollection", "geometries": usable}


###############################################################################
def _valid_noaa_geometry(value: object) -> bool:
    geometry = json_object(value)
    geometry_type = geometry.get("type")
    if geometry_type == "GeometryCollection":
        geometries = geometry.get("geometries")
        return (
            is_json_array(geometries)
            and bool(geometries)
            and all(_valid_noaa_geometry(item) for item in geometries)
        )
    if geometry_type not in {
        "Point",
        "MultiPoint",
        "LineString",
        "MultiLineString",
        "Polygon",
        "MultiPolygon",
    }:
        return False
    coordinates = geometry.get("coordinates")
    return is_json_array(coordinates) and bool(coordinates)

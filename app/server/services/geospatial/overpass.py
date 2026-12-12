from __future__ import annotations

from server.common.typing import is_json_object, json_array, json_object

import asyncio
import json
import math
import re
import threading
import time
from datetime import UTC, datetime
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from server.configurations.settings import JsonOverpassSettings, OverpassSettings
from server.services.geospatial.providers.base import (
    ProviderError,
    ProviderInvalidQueryError,
    ProviderRateLimitError,
)
from server.common.time import parse_retry_after
from server.services.geospatial.providers.http import request_timeout_seconds

# Overpass payloads can be megabytes each, so the response cache stays small.
OVERPASS_CACHE_MAX_ENTRIES = 64


###############################################################################
class OverpassServiceError(ProviderError):
    """Base exception for Overpass failures."""


###############################################################################
class OverpassRequestError(OverpassServiceError):
    """Raised when an Overpass request or response cannot be completed."""


###############################################################################
class OverpassInvalidQueryError(OverpassServiceError, ProviderInvalidQueryError):
    """Raised when a request is structurally valid but not executable."""


###############################################################################
class OverpassRateLimitError(OverpassServiceError, ProviderRateLimitError):
    """Raised when Overpass rejects a request due to rate limits."""


# Overpass tag keys and values are interpolated into the query text.
_OSM_TOKEN = re.compile(r"^[a-z][a-z0-9_:]*$")


###############################################################################
def _overpass_http_error(error: HTTPError) -> OverpassServiceError:
    """Classify an Overpass HTTP failure: 429 is capacity, other 4xx (query
    syntax) is unsupported, and 5xx (gateway, busy) is transient."""

    if error.code == 429:
        return OverpassRateLimitError(
            "Overpass rate limit exceeded.",
            retry_after_seconds=parse_retry_after(error.headers.get("Retry-After")),
        )
    if 400 <= error.code < 500 and error.code != 408:
        return OverpassInvalidQueryError(
            f"Overpass rejected the query: HTTP {error.code}."
        )
    return OverpassRequestError(f"Overpass request failed: HTTP {error.code}.")


###############################################################################
class OverpassService:
    CATEGORY_SELECTORS: dict[str, tuple[tuple[str, str], ...]] = {
        "bicycle_parking": (("amenity", "bicycle_parking"),),
        "transit_stops": (
            ("public_transport", "platform"),
            ("public_transport", "stop_position"),
            ("highway", "bus_stop"),
            ("amenity", "bus_station"),
        ),
        "rail_stations": (("railway", "station"), ("railway", "halt")),
        "food": (
            ("amenity", "cafe"),
            ("amenity", "restaurant"),
            ("amenity", "fast_food"),
        ),
        "restaurants": (("amenity", "restaurant"),),
        "restaurant": (("amenity", "restaurant"),),
        "healthcare": (
            ("amenity", "hospital"),
            ("amenity", "clinic"),
            ("amenity", "doctors"),
            ("amenity", "pharmacy"),
        ),
        "hospitals": (("amenity", "hospital"),),
        "hospital": (("amenity", "hospital"),),
        "pharmacies": (("amenity", "pharmacy"),),
        "pharmacy": (("amenity", "pharmacy"),),
        "education": (
            ("amenity", "school"),
            ("amenity", "college"),
            ("amenity", "university"),
        ),
        "schools": (("amenity", "school"),),
        "school": (("amenity", "school"),),
        "supermarkets": (("shop", "supermarket"),),
        "supermarket": (("shop", "supermarket"),),
        "parks": (("leisure", "park"),),
        "park": (("leisure", "park"),),
        "charging_stations": (("amenity", "charging_station"),),
        "charging_station": (("amenity", "charging_station"),),
        "bus_stops": (
            ("highway", "bus_stop"),
            ("public_transport", "platform"),
            ("public_transport", "stop_position"),
        ),
        "bus_stop": (
            ("highway", "bus_stop"),
            ("public_transport", "platform"),
            ("public_transport", "stop_position"),
        ),
        "airports": (("aeroway", "aerodrome"),),
        "airport": (("aeroway", "aerodrome"),),
        "attractions": (
            ("tourism", "attraction"),
            ("tourism", "museum"),
            ("tourism", "viewpoint"),
            ("historic", "monument"),
        ),
        "attraction": (("tourism", "attraction"),),
        "tourism": (
            ("tourism", "attraction"),
            ("tourism", "museum"),
            ("tourism", "viewpoint"),
            ("historic", "monument"),
        ),
    }
    DEFAULT_AMENITIES = (
        "cafe",
        "restaurant",
        "hospital",
        "pharmacy",
        "school",
        "bus_station",
        "train_station",
        "fuel",
        "supermarket",
    )
    RESIDENTIAL_BUILDING_TAGS = (
        "house",
        "residential",
        "apartments",
        "detached",
        "terrace",
        "semidetached_house",
    )
    MAX_RADIUS_M = 250_000.0
    MAX_LIMIT = 500
    MAX_FETCH_LIMIT = 2000

    # -------------------------------------------------------------------------
    def __init__(
        self,
        *,
        settings: OverpassSettings | None = None,
        base_url: str | None = None,
        fallback_urls: tuple[str, ...] | None = None,
        user_agent: str | None = None,
        timeout_s: float | None = None,
        cache_ttl_s: float | None = None,
        min_call_interval_s: float | None = None,
        default_radius_m: float | None = None,
        default_limit: int | None = None,
    ) -> None:
        configured = settings or OverpassSettings(**JsonOverpassSettings().model_dump())
        self.base_url = base_url or configured.base_url
        # An explicit endpoint means that endpoint only, unless mirrors are named.
        mirrors = (
            fallback_urls
            if fallback_urls is not None
            else (() if base_url else tuple(configured.fallback_urls))
        )
        self.endpoints = tuple(
            dict.fromkeys([self.base_url, *(url for url in mirrors if url)])
        )
        self._preferred_endpoint = 0
        self.user_agent = user_agent or configured.user_agent
        self.timeout_s = timeout_s if timeout_s is not None else configured.timeout
        self.cache_ttl_s = max(
            cache_ttl_s if cache_ttl_s is not None else configured.cache_ttl_s,
            30.0,
        )
        self.min_call_interval_s = max(
            min_call_interval_s
            if min_call_interval_s is not None
            else configured.min_call_interval_s,
            0.05,
        )
        self.default_radius_m = max(
            default_radius_m
            if default_radius_m is not None
            else configured.default_radius_m,
            100.0,
        )
        self.default_limit = max(
            1,
            default_limit if default_limit is not None else configured.default_limit,
        )
        self._lock = threading.Lock()
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._last_request_at = 0.0

    # -------------------------------------------------------------------------
    async def get_nearby_poi(
        self,
        *,
        latitude: float,
        longitude: float,
        radius_m: float | None = None,
        amenity_tags: list[str] | None = None,
        categories: list[str] | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        resolved_radius_m = min(
            max(radius_m or self.default_radius_m, 100.0), self.MAX_RADIUS_M
        )
        resolved_limit = min(self.MAX_LIMIT, max(1, limit or self.default_limit))
        tags = [
            tag.strip()
            for tag in (amenity_tags or list(self.DEFAULT_AMENITIES))
            if tag and tag.strip()
        ]
        if categories and amenity_tags is None:
            tags = []
        if not tags:
            tags = [] if categories else list(self.DEFAULT_AMENITIES)
        selectors = [
            *[("amenity", tag) for tag in tags],
            *[
                selector
                for category in (categories or [])
                for selector in self._category_selectors(category)
            ],
        ]
        selectors = list(
            dict.fromkeys(
                selector
                for selector in selectors
                if _OSM_TOKEN.fullmatch(selector[0])
                and _OSM_TOKEN.fullmatch(selector[1])
            )
        )
        if categories and not selectors:
            raise OverpassInvalidQueryError(
                "No supported OpenStreetMap POI category was requested."
            )
        # Overpass returns elements in its own order, not by distance; fetch
        # more than requested so the nearest ones survive the trim below.
        fetch_limit = min(self.MAX_FETCH_LIMIT, resolved_limit * 4)
        payload = await asyncio.to_thread(
            self._query_overpass,
            latitude=latitude,
            longitude=longitude,
            radius_m=resolved_radius_m,
            selectors=selectors,
            limit=fetch_limit,
        )
        elements = json_array(payload.get("elements"))
        # The queried keys name each element's category, so non-amenity
        # selectors (shop, leisure, aeroway, tourism, ...) keep their results.
        category_keys = tuple(
            dict.fromkeys(
                [
                    *(key for key, _ in selectors),
                    "amenity",
                    "public_transport",
                    "railway",
                    "highway",
                ]
            )
        )
        points: list[dict[str, Any]] = []
        for raw in elements:
            if not is_json_object(raw):
                continue
            tags_payload = json_object(raw.get("tags"))
            category = next(
                (
                    tags_payload.get(key)
                    for key in category_keys
                    if tags_payload.get(key)
                ),
                None,
            )
            if not category:
                continue
            lat = raw.get("lat")
            lon = raw.get("lon")
            if lat is None or lon is None:
                center = json_object(raw.get("center"))
                lat = center.get("lat")
                lon = center.get("lon")
            try:
                lat_value = float(str(lat))
                lon_value = float(str(lon))
            except TypeError, ValueError:
                continue
            distance_m = self._haversine_distance_m(
                latitude, longitude, lat_value, lon_value
            )
            points.append(
                {
                    "id": str(raw.get("id")),
                    "name": tags_payload.get("name") or f"{category.title()}",
                    "amenity": str(tags_payload.get("amenity") or ""),
                    "category": str(category),
                    "latitude": lat_value,
                    "longitude": lon_value,
                    "distance_m": round(distance_m, 1),
                }
            )
        points.sort(key=lambda item: float(item.get("distance_m") or 0.0))
        trimmed = points[:resolved_limit]
        fetched_at = datetime.now(UTC).isoformat()
        # Only a server-side cut can hide nearer results; trimming the sorted
        # list to the requested limit is the intended answer.
        truncated = len(elements) >= fetch_limit
        return {
            "provider": "overpass",
            "kind": "poi_amenities",
            "source_url": self.active_url,
            "fetched_at": fetched_at,
            "result_status": (
                "partial" if truncated else "valid_empty" if not trimmed else "ok"
            ),
            "result_type": "features",
            "partial": truncated,
            "latitude": latitude,
            "longitude": longitude,
            "radius_m": resolved_radius_m,
            "total_results": len(points),
            "returned_results": len(trimmed),
            "limit": resolved_limit,
            "truncated": truncated,
            "items": trimmed,
            "resolved_at": fetched_at,
            "coverage": {
                "type": "circle",
                "center": {"latitude": latitude, "longitude": longitude},
                "radius_m": resolved_radius_m,
            },
            "spatial_resolution": "point features",
            "units": {"distance_m": "m", "radius_m": "m"},
            "attribution": "© OpenStreetMap contributors (ODbL)",
        }

    # -------------------------------------------------------------------------
    @classmethod
    def _category_selectors(cls, category: object) -> tuple[tuple[str, str], ...]:
        """Resolve a category to OSM selectors.

        Named groups win; otherwise an explicit ``key=value`` tag or a bare
        OSM amenity value (``university``) is queried as written.
        """

        normalized = cls._normalize_category(category)
        known = cls.CATEGORY_SELECTORS.get(normalized)
        if known is not None:
            return known
        text = str(category or "").strip().casefold()
        key, separator, value = text.partition("=")
        if separator:
            return ((key.strip(), value.strip()),)
        return (("amenity", normalized),) if normalized else ()

    # -------------------------------------------------------------------------
    @staticmethod
    def _normalize_category(value: object) -> str:
        normalized = str(value or "").strip().casefold().replace("-", "_")
        normalized = normalized.replace(" ", "_")
        aliases = {
            "restaurant": "restaurant",
            "restaurants": "restaurants",
            "hospital": "hospital",
            "hospitals": "hospitals",
            "pharmacy": "pharmacy",
            "pharmacies": "pharmacies",
            "school": "school",
            "schools": "schools",
            "supermarket": "supermarket",
            "supermarkets": "supermarkets",
            "park": "park",
            "parks": "parks",
            "charging": "charging_station",
            "ev_charging": "charging_station",
            "charging_stations": "charging_stations",
            "bus_stops": "bus_stops",
            "rail_stations": "rail_stations",
            "aeroway": "airports",
            "aerodrome": "airports",
            "aerodromes": "airports",
            "tourist_attractions": "attractions",
            "landmarks": "attractions",
            "sightseeing": "attractions",
        }
        return aliases.get(normalized, normalized)

    # -------------------------------------------------------------------------
    async def get_residential_buildings(
        self,
        *,
        latitude: float,
        longitude: float,
        radius_m: float | None = None,
        limit: int | None = None,
    ) -> dict[str, Any]:
        resolved_radius_m = max(radius_m or self.default_radius_m, 100.0)
        resolved_limit = max(1, min(limit or self.default_limit, 500))
        payload = await asyncio.to_thread(
            self._query_buildings,
            latitude=latitude,
            longitude=longitude,
            radius_m=resolved_radius_m,
            limit=resolved_limit,
        )
        elements = json_array(payload.get("elements"))
        features: list[dict[str, Any]] = []
        for raw in elements:
            if not is_json_object(raw) or raw.get("type") != "way":
                continue
            tags = json_object(raw.get("tags"))
            building_type = str(tags.get("building") or "").strip()
            if building_type not in self.RESIDENTIAL_BUILDING_TAGS:
                continue
            geometry = json_array(raw.get("geometry"))
            coordinates = [
                [float(point["lon"]), float(point["lat"])]
                for point in geometry
                if is_json_object(point)
                and isinstance(point.get("lat"), int | float)
                and isinstance(point.get("lon"), int | float)
            ]
            if len(coordinates) < 3:
                continue
            if coordinates[0] != coordinates[-1]:
                coordinates.append(coordinates[0])
            features.append(
                {
                    "type": "Feature",
                    "id": f"way/{raw.get('id')}",
                    "geometry": {"type": "Polygon", "coordinates": [coordinates]},
                    "properties": {
                        "name": tags.get("name"),
                        "building": building_type,
                        "source": "openstreetmap",
                    },
                }
            )
            if len(features) >= resolved_limit:
                break
        return {
            "type": "FeatureCollection",
            "features": features,
            "metadata": {
                "provider": "overpass",
                "kind": "residential_buildings",
                "radius_m": resolved_radius_m,
                "attribution": "© OpenStreetMap contributors (ODbL)",
                "resolved_at": datetime.now(UTC).isoformat(),
            },
        }

    # -------------------------------------------------------------------------
    def _query_overpass(
        self,
        *,
        latitude: float,
        longitude: float,
        radius_m: float,
        selectors: list[tuple[str, str]],
        limit: int,
    ) -> dict[str, Any]:
        cache_key = f"{latitude:.5f}:{longitude:.5f}:{radius_m:.0f}:{','.join(f'{key}={value}' for key, value in sorted(selectors))}:{limit}"
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached
        self._wait_for_rate_limit_slot()
        filters = "\n".join(
            [
                f'node["{key}"="{value}"](around:{int(radius_m)},{latitude:.6f},{longitude:.6f});'
                f'\nway["{key}"="{value}"](around:{int(radius_m)},{latitude:.6f},{longitude:.6f});'
                f'\nrelation["{key}"="{value}"](around:{int(radius_m)},{latitude:.6f},{longitude:.6f});'
                for key, value in selectors
            ]
        )
        query = f"[out:json][timeout:25];\n(\n{filters}\n);\nout center {limit};"
        data = self._post(query)
        self._cache_set(cache_key, data)
        return data

    # -------------------------------------------------------------------------
    def _query_buildings(
        self,
        *,
        latitude: float,
        longitude: float,
        radius_m: float,
        limit: int,
    ) -> dict[str, Any]:
        cache_key = f"buildings:{latitude:.5f}:{longitude:.5f}:{radius_m:.0f}:{limit}"
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached
        self._wait_for_rate_limit_slot()
        filters = "\n".join(
            f'way["building"="{tag}"](around:{int(radius_m)},{latitude:.6f},{longitude:.6f});'
            for tag in self.RESIDENTIAL_BUILDING_TAGS
        )
        query = f"[out:json][timeout:25];\n(\n{filters}\n);\nout tags geom {limit};"
        data = self._post(query)
        self._cache_set(cache_key, data)
        return data

    # -------------------------------------------------------------------------
    @property
    def active_url(self) -> str:
        """The instance that answered last, which later queries try first."""

        return self.endpoints[self._preferred_endpoint]

    # -------------------------------------------------------------------------
    def _post(self, query: str) -> dict[str, Any]:
        """Run a query, failing over to the next instance when one is down.

        Instances are tried from the one that last answered. A rejected query
        is the query's fault and is raised at once; an unreachable, timed-out,
        overloaded or malformed instance moves on to the next. Each instance
        gets an equal share of the remaining provider timeout so a hung first
        instance cannot use up the budget the others need.
        """

        payload = urlencode({"data": query}).encode("utf-8")
        budget = request_timeout_seconds()
        deadline = None if budget is None else time.monotonic() + budget
        count = len(self.endpoints)
        start = self._preferred_endpoint
        last_error: OverpassServiceError | None = None
        for offset in range(count):
            index = (start + offset) % count
            timeout = self.timeout_s
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                timeout = min(timeout, remaining / (count - offset))
            request = Request(
                self.endpoints[index],
                data=payload,
                headers={
                    "User-Agent": self.user_agent,
                    "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                },
            )
            try:
                with urlopen(request, timeout=timeout) as response:
                    body = response.read().decode("utf-8")
                data = json.loads(body)
            except HTTPError as exc:
                last_error = _overpass_http_error(exc)
                if isinstance(last_error, OverpassInvalidQueryError):
                    raise last_error from exc
                continue
            except (URLError, TimeoutError, OSError) as exc:
                last_error = OverpassRequestError(f"Overpass request failed: {exc}")
                continue
            except (UnicodeDecodeError, json.JSONDecodeError):
                last_error = OverpassRequestError(
                    "Overpass response was not valid JSON."
                )
                continue
            if not is_json_object(data):
                last_error = OverpassRequestError(
                    "Overpass response payload is malformed."
                )
                continue
            self._preferred_endpoint = index
            return data
        raise last_error or OverpassRequestError("Overpass request timed out.")

    # -------------------------------------------------------------------------
    def _cache_get(self, cache_key: str) -> dict[str, Any] | None:
        with self._lock:
            cached = self._cache.get(cache_key)
            if cached is None:
                return None
            ts, payload = cached
            if time.time() - ts > self.cache_ttl_s:
                self._cache.pop(cache_key, None)
                return None
            return dict(payload)

    # -------------------------------------------------------------------------
    def _cache_set(self, cache_key: str, payload: dict[str, Any]) -> None:
        with self._lock:
            now = time.time()
            for key in [
                key
                for key, (ts, _payload) in self._cache.items()
                if now - ts > self.cache_ttl_s
            ]:
                del self._cache[key]
            # Re-inserting keeps dict order equal to insertion age.
            self._cache.pop(cache_key, None)
            self._cache[cache_key] = (now, payload)
            while len(self._cache) > OVERPASS_CACHE_MAX_ENTRIES:
                del self._cache[next(iter(self._cache))]

    # -------------------------------------------------------------------------
    def _wait_for_rate_limit_slot(self) -> None:
        with self._lock:
            now = time.time()
            delay = self.min_call_interval_s - (now - self._last_request_at)
        if delay > 0:
            time.sleep(delay)
        with self._lock:
            self._last_request_at = time.time()

    # -------------------------------------------------------------------------
    def _haversine_distance_m(
        self, lat1: float, lon1: float, lat2: float, lon2: float
    ) -> float:
        radius = 6371000.0
        phi1 = math.radians(lat1)
        phi2 = math.radians(lat2)
        d_phi = math.radians(lat2 - lat1)
        d_lambda = math.radians(lon2 - lon1)
        a = (
            math.sin(d_phi / 2.0) ** 2
            + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2.0) ** 2
        )
        c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
        return radius * c

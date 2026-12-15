from __future__ import annotations

from server.common.typing import is_json_array, is_json_object, json_object

from urllib.parse import urlencode

from server.configurations.settings import NominatimSettings
from server.services.geospatial.cache import CacheLookupStatus, GeospatialCache
from server.services.geospatial.normalizers import float_or_none
from server.services.geospatial.providers.base import (
    GeospatialProvider,
    ProviderError,
    ProviderInvalidQueryError,
    ProviderMalformedPayloadError,
    ProviderRequest,
    ProviderResponse,
)
from server.services.geospatial.providers.http import (
    JsonFetcher,
    call_json_fetcher,
    fetch_json_url,
)


###############################################################################
class NominatimProvider(GeospatialProvider):
    provider_id = "nominatim"

    # -------------------------------------------------------------------------
    def __init__(
        self,
        *,
        settings: NominatimSettings | None = None,
        fetcher: JsonFetcher | None = None,
        cache: GeospatialCache | None = None,
    ) -> None:
        self.fetcher = fetcher or fetch_json_url
        self.cache = cache or GeospatialCache()
        configured = settings or NominatimSettings()
        self.base_url = configured.base_url
        self.user_agent = configured.user_agent

    # -------------------------------------------------------------------------
    async def fetch(self, request: ProviderRequest) -> ProviderResponse:
        query = str(
            request.params.get("query") or request.params.get("q") or ""
        ).strip()
        if not query:
            raise ProviderInvalidQueryError(
                "Provide a location query before geocoding."
            )
        url = self._url(query)
        cache_key = f"{self.provider_id}:{url}"
        cached = self.cache.get(cache_key)
        if cached.status == CacheLookupStatus.HIT and is_json_object(cached.value):
            return ProviderResponse(
                capability_id=request.capability_id,
                provider_id=self.provider_id,
                payload=cached.value,
                result_type="metadata",
                result_status="ok" if cached.value.get("results") else "valid_empty",
                attribution=["OpenStreetMap contributors", "Nominatim"],
            )
        try:
            payload = await call_json_fetcher(
                self.fetcher,
                url,
                {"User-Agent": self.user_agent},
            )
            normalized = self._normalize(payload, query=query)
            self.cache.set(
                cache_key,
                normalized,
                ttl_seconds=3600,
                stale_while_revalidate_seconds=86400,
            )
            return ProviderResponse(
                capability_id=request.capability_id,
                provider_id=self.provider_id,
                payload=normalized,
                result_type="metadata",
                result_status="ok" if normalized.get("results") else "valid_empty",
                attribution=["OpenStreetMap contributors", "Nominatim"],
            )
        except ProviderError:
            cached = self.cache.get(cache_key)
            if cached.status == CacheLookupStatus.STALE and is_json_object(
                cached.value
            ):
                return ProviderResponse(
                    capability_id=request.capability_id,
                    provider_id=self.provider_id,
                    payload=cached.value,
                    attribution=["OpenStreetMap contributors", "Nominatim"],
                    warnings=[
                        "Nominatim request failed; serving stale geocode result."
                    ],
                    stale=True,
                    result_type="metadata",
                    result_status="stale",
                )
            raise

    # -------------------------------------------------------------------------
    def _url(self, query: str) -> str:
        params = {
            "q": query,
            "format": "jsonv2",
            "limit": "5",
            "addressdetails": "1",
        }
        return f"{self.base_url}?{urlencode(params)}"

    # -------------------------------------------------------------------------
    def _normalize(self, payload: object, *, query: str) -> dict[str, object]:
        if not is_json_array(payload):
            raise ProviderMalformedPayloadError(
                "Nominatim search payload must be a list."
            )
        results: list[dict[str, object]] = []
        for item in payload:
            item = json_object(item)
            if not item:
                continue
            lat = float_or_none(item.get("lat"))
            lon = float_or_none(item.get("lon"))
            if lat is None or lon is None:
                continue
            results.append(
                {
                    "id": item.get("place_id") or item.get("osm_id"),
                    "name": item.get("display_name") or item.get("name"),
                    "latitude": lat,
                    "longitude": lon,
                    "bbox": _bbox_west_south_east_north(item.get("boundingbox")),
                    "category": item.get("category"),
                    "type": item.get("type"),
                    "importance": item.get("importance"),
                }
            )
        return {
            "renderingMode": "metadata-only",
            "query": query,
            "results": results,
            "resultCount": len(results),
        }


###############################################################################
def _bbox_west_south_east_north(value: object) -> list[float] | None:
    """Nominatim lists [south, north, west, east] as strings; AEGIS uses numeric
    [west, south, east, north]."""

    if not is_json_array(value) or len(value) != 4:
        return None
    south, north, west, east = (float_or_none(item) for item in value)
    if None in (south, north, west, east):
        return None
    return [west, south, east, north]  # pyright: ignore[reportReturnType]

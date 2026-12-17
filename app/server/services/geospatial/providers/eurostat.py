from __future__ import annotations

from server.common.typing import is_json_array, is_json_object, json_array, json_object

import math
from typing import Any
from urllib.parse import urlencode

from server.services.geospatial.cache import CacheLookupStatus, GeospatialCache
from server.services.geospatial.land_mask import country_at
from server.services.geospatial.providers._request import request_center
from server.services.geospatial.providers.base import (
    GeospatialProvider,
    ProviderInvalidQueryError,
    ProviderLocationRequiredError,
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

EUROSTAT_DATA_URL = (
    "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data"
)
# Indicator capabilities with a live value: dataset, fixed dimension filters
# and the metric label.
EUROSTAT_INDICATORS: dict[str, tuple[str, dict[str, str], str]] = {
    "eurostat_regional_demographics": ("demo_r_d3dens", {}, "Population density"),
    "eurostat_housing_market": (
        "prc_hpi_q",
        {"purchase": "TOTAL", "unit": "I15_Q"},
        "House price index (all dwellings, 2015=100)",
    ),
}
# Eurostat codes differ from ISO 3166 alpha-2 for two members.
EUROSTAT_COUNTRY_CODES = {"GR": "EL", "GB": "UK"}


###############################################################################
class EurostatProvider(GeospatialProvider):
    provider_id = "eurostat"

    # -------------------------------------------------------------------------
    def __init__(
        self,
        *,
        fetcher: JsonFetcher | None = None,
        cache: GeospatialCache | None = None,
        cache_ttl_seconds: int = 3600,
        stale_while_revalidate_seconds: int = 86400,
    ) -> None:
        self.fetcher = fetcher or fetch_json_url
        self.cache = cache or GeospatialCache()
        self.cache_ttl_seconds = cache_ttl_seconds
        self.stale_while_revalidate_seconds = stale_while_revalidate_seconds

    # -------------------------------------------------------------------------
    async def fetch(self, request: ProviderRequest) -> ProviderResponse:
        metadata = _metadata(request)
        if request.capability_id == "eurostat_nuts_regions":
            payload = {
                "renderingMode": "vector-tile",
                "status": "dataset-ingestion",
                "sourceUrl": request.params.get("source_url") or metadata.get("url"),
                "tileManifestUrl": request.params.get("tile_manifest_url"),
                "joinKey": "NUTS_ID",
                "expectedGeometry": "Polygon",
                "freshnessLabel": "Preprocessed NUTS geometry source",
            }
        elif request.params.get("joined_features"):
            payload = _build_choropleth_payload(request, metadata)
        elif request.capability_id in EUROSTAT_INDICATORS and _has_point(request):
            return await self._latest_value(request, metadata)
        else:
            payload = {
                "renderingMode": "metadata-only",
                "status": "metadata-only",
                "datasetUrl": metadata.get("url"),
                "metric": request.params.get("metric") or metadata.get("label"),
                "source": "Eurostat",
                "joinRequired": True,
                "joinKey": "NUTS_ID",
                "message": (
                    "Eurostat statistical indicators require a materialized NUTS "
                    "geometry join before choropleth rendering."
                ),
            }
        if request.params.get("live_validate") and payload.get("datasetUrl"):
            return await self._validated_response(request, metadata, payload)
        return _response(request, metadata, payload)

    # -------------------------------------------------------------------------
    async def _latest_value(
        self, request: ProviderRequest, metadata: dict[str, Any]
    ) -> ProviderResponse:
        """Latest national value of the indicator for the place's country."""

        dataset, dimensions, metric = EUROSTAT_INDICATORS[request.capability_id]
        latitude, longitude = request_center(request)
        iso_code = country_at(longitude, latitude)
        if iso_code is None:
            raise ProviderInvalidQueryError(
                "The location is not inside a country covered by Eurostat."
            )
        geo = EUROSTAT_COUNTRY_CODES.get(iso_code, iso_code)
        url = f"{EUROSTAT_DATA_URL}/{dataset}?" + urlencode(
            {
                "format": "JSON",
                "lang": "EN",
                "geo": geo,
                "lastTimePeriod": 1,
                **dimensions,
            }
        )
        payload = await call_json_fetcher(self.fetcher, url, None)
        reading = _latest_reading(payload)
        if reading is None:
            raise ProviderInvalidQueryError(
                f"Eurostat publishes no {metric.lower()} for country '{geo}' "
                "(it covers EU and EEA members and candidates)."
            )
        value, period, unit, geo_label = reading
        return _response(
            request,
            metadata,
            {
                "renderingMode": "metadata-only",
                "source": "Eurostat",
                "dataset": dataset.upper(),
                "metric": metric,
                "value": value,
                "unit": unit,
                "period": period,
                "geo": geo,
                "geoLabel": geo_label,
                "geoLevel": "country (NUTS 0)",
                "latitude": latitude,
                "longitude": longitude,
                "datasetUrl": url,
            },
            warnings=[
                f"Value is for {geo_label} as a whole; Eurostat's regional "
                "(NUTS 2/3) breakdown is not queried."
            ],
            source_url=url,
        )

    # -------------------------------------------------------------------------
    async def _validated_response(
        self,
        request: ProviderRequest,
        metadata: dict[str, Any],
        payload: dict[str, Any],
    ) -> ProviderResponse:
        dataset_url = str(payload.get("datasetUrl") or "").strip()
        cache_key = f"{self.provider_id}:{request.capability_id}:{dataset_url}"
        cached = self.cache.get(cache_key)
        if cached.status == CacheLookupStatus.HIT and is_json_object(cached.value):
            return _response(
                request, metadata, {**payload, "jsonStatMetadata": cached.value}
            )
        try:
            metadata_payload = await call_json_fetcher(self.fetcher, dataset_url, None)
        except Exception as exc:
            if cached.status == CacheLookupStatus.STALE and is_json_object(
                cached.value
            ):
                return _response(
                    request,
                    metadata,
                    {**payload, "jsonStatMetadata": cached.value},
                    stale=True,
                    warnings=[
                        "Eurostat JSON-stat metadata refresh failed; using stale metadata."
                    ],
                )
            if isinstance(exc, ProviderUnavailableError):
                raise
            raise ProviderUnavailableError(
                "Eurostat JSON-stat metadata fetch failed."
            ) from exc
        normalized = _normalize_jsonstat_metadata(metadata_payload)
        if normalized is None:
            if cached.status == CacheLookupStatus.STALE and is_json_object(
                cached.value
            ):
                return _response(
                    request,
                    metadata,
                    {**payload, "jsonStatMetadata": cached.value},
                    stale=True,
                    warnings=[
                        "Eurostat JSON-stat metadata was malformed; using stale metadata."
                    ],
                )
            raise ProviderUnavailableError("Eurostat JSON-stat metadata was malformed.")
        self.cache.set(
            cache_key,
            normalized,
            ttl_seconds=self.cache_ttl_seconds,
            stale_while_revalidate_seconds=self.stale_while_revalidate_seconds,
        )
        return _response(request, metadata, {**payload, "jsonStatMetadata": normalized})


###############################################################################
def _has_point(request: ProviderRequest) -> bool:
    try:
        request_center(request)
    except ProviderLocationRequiredError:
        return False
    return True


###############################################################################
def _latest_reading(payload: Any) -> tuple[float, str, str, str] | None:
    """Value, period, unit and geo label of a one-observation JSON-stat reply."""

    data = json_object(payload)
    if not is_json_object(data.get("dimension")):
        raise ProviderMalformedPayloadError("Eurostat JSON-stat reply is malformed.")
    raw = json_object(data.get("value")).get("0")
    if raw is None:
        return None
    if (
        isinstance(raw, bool)
        or not isinstance(raw, int | float)
        or not math.isfinite(raw)
    ):
        raise ProviderMalformedPayloadError("Eurostat value is not a finite number.")

    def first_label(dimension: str) -> str:
        category = json_object(json_object(data["dimension"]).get(dimension)).get(
            "category"
        )
        labels = json_object(json_object(category).get("label"))
        return str(next(iter(labels.values()), "")) if labels else ""

    index = json_object(
        json_object(json_object(data["dimension"]).get("time")).get("category")
    ).get("index")
    period = str(next(iter(json_object(index)), ""))
    return float(raw), period, first_label("unit"), first_label("geo")


###############################################################################
def _metadata(request: ProviderRequest) -> dict[str, Any]:
    value = request.params.get("metadata")
    return dict(value) if is_json_object(value) else {}


###############################################################################
def _response(
    request: ProviderRequest,
    metadata: dict[str, Any],
    payload: dict[str, Any],
    *,
    stale: bool = False,
    warnings: list[str] | None = None,
    source_url: str | None = None,
) -> ProviderResponse:
    return ProviderResponse(
        capability_id=request.capability_id,
        provider_id=EurostatProvider.provider_id,
        payload=payload,
        result_type="features" if "features" in payload else "metadata",
        attribution=[str(metadata.get("attribution") or "Eurostat")],
        warnings=warnings or [],
        stale=stale,
        source_url=source_url,
    )


###############################################################################
def _normalize_jsonstat_metadata(value: Any) -> dict[str, Any] | None:
    if not is_json_object(value):
        return None
    dimensions = value.get("dimension")
    ids = value.get("id")
    size = value.get("size")
    if not is_json_object(dimensions) or not is_json_array(ids):
        return None
    return {
        "id": [str(item) for item in ids],
        "size": json_array(size),
        "dimensions": sorted(str(key) for key in dimensions),
        "label": value.get("label"),
        "updated": value.get("updated"),
    }


###############################################################################
def _build_choropleth_payload(
    request: ProviderRequest, metadata: dict[str, Any]
) -> dict[str, Any]:
    joined = request.params.get("joined_features")
    features = list(joined) if is_json_array(joined) else []
    metric = str(request.params.get("metric") or metadata.get("label") or "value")
    values = [
        float(feature.get("properties", {}).get("value"))
        for feature in features
        if is_json_object(feature)
        and is_json_object(feature.get("properties"))
        and isinstance(feature["properties"].get("value"), int | float)
    ]
    bins = _legend_bins(values)
    enriched_features: list[dict[str, Any]] = []
    for feature in features:
        if not is_json_object(feature):
            continue
        properties = json_object(feature.get("properties"))
        properties.setdefault("metric", metric)
        properties.setdefault(
            "vintage", request.params.get("vintage") or metadata.get("vintage")
        )
        properties.setdefault("source", "Eurostat")
        if request.params.get("margin_of_error") is not None:
            properties.setdefault("marginOfError", request.params["margin_of_error"])
        enriched_features.append({**feature, "properties": properties})
    return {
        "renderingMode": "choropleth",
        "status": "joined",
        "metric": metric,
        "vintage": request.params.get("vintage") or metadata.get("vintage"),
        "marginOfError": request.params.get("margin_of_error"),
        "source": "Eurostat",
        "joinKey": "NUTS_ID",
        "legendBins": bins,
        "features": enriched_features,
        "featureCollection": {
            "type": "FeatureCollection",
            "features": enriched_features,
        },
    }


###############################################################################
def _legend_bins(values: list[float]) -> list[dict[str, float]]:
    if not values:
        return []
    low = min(values)
    high = max(values)
    if low == high:
        return [{"min": low, "max": high}]
    step = (high - low) / 4
    return [
        {"min": low + step * index, "max": low + step * (index + 1)}
        for index in range(4)
    ]

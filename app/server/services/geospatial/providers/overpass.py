from __future__ import annotations

from server.common.typing import is_json_array, json_array, json_object

from typing import Any

from server.configurations.settings import OverpassSettings
from server.services.geospatial.normalizers import (
    NormalizationError,
    normalize_poi_feature,
)
from server.services.geospatial.overpass import (
    OverpassInvalidQueryError,
    OverpassRateLimitError,
    OverpassRequestError,
    OverpassService,
    OverpassServiceError,
)
from server.services.geospatial.providers._request import (
    request_center,
    request_radius_m,
)
from server.services.geospatial.providers.base import (
    GeospatialProvider,
    ProviderInvalidQueryError,
    ProviderRequest,
    ProviderRateLimitError,
    ProviderResponse,
    ProviderUnavailableError,
)

AMENITY_GROUPS = {
    "food": ["cafe", "restaurant", "bar", "fast_food"],
    "healthcare": ["hospital", "clinic", "pharmacy", "doctors"],
    "transit": ["bus_station", "train_station", "taxi", "ferry_terminal"],
    "education": ["school", "college", "university", "library"],
    "emergency": ["hospital", "fire_station", "police", "shelter"],
    "fuel": ["fuel", "charging_station"],
}


###############################################################################
class OverpassProvider(GeospatialProvider):
    provider_id = "overpass"

    # -------------------------------------------------------------------------
    def __init__(
        self,
        *,
        service: OverpassService | None = None,
        settings: OverpassSettings | None = None,
    ) -> None:
        self.service = service or OverpassService(settings=settings)

    # -------------------------------------------------------------------------
    async def fetch(self, request: ProviderRequest) -> ProviderResponse:
        latitude, longitude = request_center(request)
        radius_m = request_radius_m(request, self.service.default_radius_m)
        if request.capability_id == "overpass_residential_buildings":
            try:
                payload = await self.service.get_residential_buildings(
                    latitude=latitude,
                    longitude=longitude,
                    radius_m=radius_m,
                    limit=_optional_int(request.params.get("limit")),
                )
            except OverpassRateLimitError as exc:
                raise ProviderRateLimitError(
                    str(exc), retry_after_seconds=exc.retry_after_seconds
                ) from exc
            except OverpassInvalidQueryError as exc:
                raise ProviderInvalidQueryError(str(exc)) from exc
            except OverpassRequestError as exc:
                raise ProviderUnavailableError(str(exc)) from exc
            except (OverpassServiceError, ValueError) as exc:
                raise ProviderUnavailableError(str(exc)) from exc
            truncated = bool(payload.get("truncated"))
            return ProviderResponse(
                capability_id=request.capability_id,
                provider_id=self.provider_id,
                payload=payload,
                attribution=["© OpenStreetMap contributors (ODbL)"],
                coverage={
                    "type": "circle",
                    "center": {"latitude": latitude, "longitude": longitude},
                    "radius_m": radius_m,
                    "truncated": truncated,
                },
                warnings=_truncation_warning(payload.get("limit")) if truncated else [],
                partial=truncated,
                spatial_resolution="building footprints",
                source_url=getattr(self.service, "active_url", None),
                result_type="features",
                result_status=(
                    "partial"
                    if truncated
                    else "valid_empty"
                    if not json_array(payload.get("features"))
                    else "ok"
                ),
            )
        tags = request.params.get("amenity_tags")
        amenity_tags = [str(tag) for tag in tags] if is_json_array(tags) else None
        categories, applied_filters = _requested_categories(request.params)
        if amenity_tags is None and categories is not None and len(categories) == 1:
            amenity_tags = AMENITY_GROUPS.get(categories[0].lower())
            if amenity_tags is not None:
                categories = None
        try:
            payload = await self.service.get_nearby_poi(
                latitude=latitude,
                longitude=longitude,
                radius_m=radius_m,
                amenity_tags=amenity_tags,
                categories=categories,
                limit=_optional_int(request.params.get("limit")),
            )
        except OverpassRateLimitError as exc:
            raise ProviderRateLimitError(
                str(exc), retry_after_seconds=exc.retry_after_seconds
            ) from exc
        except OverpassInvalidQueryError as exc:
            raise ProviderInvalidQueryError(str(exc)) from exc
        except OverpassRequestError as exc:
            raise ProviderUnavailableError(str(exc)) from exc
        except (OverpassServiceError, ValueError) as exc:
            raise ProviderUnavailableError(str(exc)) from exc
        features: list[dict[str, Any]] = []
        for item in json_array(payload.get("items")):
            item = json_object(item)
            if not item:
                continue
            try:
                feature = normalize_poi_feature(
                    {
                        **item,
                        "category": item.get("category") or item.get("amenity"),
                    },
                    source=self.provider_id,
                    category=str(
                        item.get("category") or item.get("amenity") or "amenity"
                    ),
                )
            except NormalizationError:
                continue
            features.append(feature.model_dump(mode="json"))
        return ProviderResponse(
            capability_id=request.capability_id,
            provider_id=self.provider_id,
            payload={
                "renderingMode": "clustered-points",
                "features": features,
                "totalResults": payload.get("total_results", len(features)),
                "returnedResults": payload.get("returned_results", len(features)),
                "limit": payload.get("limit"),
                "truncated": bool(payload.get("truncated")),
                "center": {"latitude": latitude, "longitude": longitude},
                "radiusM": radius_m,
                "resolvedAt": payload.get("resolved_at"),
            },
            applied_filters=applied_filters,
            attribution=[
                str(payload.get("attribution") or "© OpenStreetMap contributors (ODbL)")
            ],
            coverage={
                "type": "circle",
                "center": {"latitude": latitude, "longitude": longitude},
                "radius_m": radius_m,
                "truncated": bool(payload.get("truncated")),
            },
            warnings=[
                *(
                    _truncation_warning(payload.get("limit"))
                    if payload.get("truncated")
                    else _unlisted_category_warning(categories)
                    if not features
                    else []
                ),
                *_unrecorded_faith_warning(payload.get("unrecorded_faith")),
            ],
            spatial_resolution="point features",
            units={"distance_m": "m", "radius_m": "m"},
            source_url=getattr(self.service, "active_url", None),
            result_type="features",
            result_status=(
                "partial"
                if bool(payload.get("truncated"))
                else "valid_empty"
                if not features
                else "ok"
            ),
            partial=bool(payload.get("truncated")),
        )


###############################################################################
def _requested_categories(
    params: dict[str, Any],
) -> tuple[list[str] | None, list[str]]:
    """The categories asked for, and the ``filters`` keys that named them.

    The argument schema offers several names, and callers also put them under
    ``filters``; an unread one would return every kind of place as if asked.
    """

    filters = json_object(params.get("filters"))
    for source in (params, filters):
        for key in ("poi_categories", "categories", "category"):
            value = source.get(key)
            items = value if is_json_array(value) else [value]
            names = [str(item).strip() for item in items if str(item or "").strip()]
            if names:
                return names, [key] if source is filters else []
    query = str(params.get("query") or "").strip()
    return ([query] if OverpassService.names_category(query) else None), []


###############################################################################
def _unlisted_category_warning(categories: list[str] | None) -> list[str]:
    """Nothing tagged with an unlisted word is not proof that no such place exists."""

    unlisted = [
        name
        for name in categories or []
        if "=" not in name and not OverpassService.names_category(name)
    ]
    if not unlisted:
        return []
    return [
        f"No place here is tagged {', '.join(unlisted)} in OpenStreetMap, which may "
        "use another tag for it. Retry with the exact tag as key=value, such as "
        "leisure=swimming_pool for pools."
    ]


###############################################################################
def _unrecorded_faith_warning(count: object) -> list[str]:
    if not count:
        return []
    return [
        f"{count} more places of worship here have no faith recorded in "
        "OpenStreetMap and are not counted."
    ]


###############################################################################
def _truncation_warning(limit: object) -> list[str]:
    return [
        f"Results were capped at {limit}; nearer or further features may be missing. "
        "Narrow the area or raise limit."
    ]


###############################################################################
def _optional_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except TypeError, ValueError:
        return None

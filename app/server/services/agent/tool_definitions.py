"""Strict input models for the native model-facing tool primitives."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from server.domain.agent.capability_route import CapabilityRoute
from server.domain.agent.map_plan import MapAction
from server.domain.agent.tool_result import INSPECT_PAGE_LIMIT


###############################################################################
class StrictToolInput(BaseModel):
    model_config = ConfigDict(extra="forbid")


###############################################################################
class ResolveLocationInput(StrictToolInput):
    query: str | None = Field(default=None, min_length=1, max_length=300)
    target_id: str | None = Field(default=None, min_length=1, max_length=200)
    expected_location_type: (
        Literal[
            "address",
            "airport",
            "city",
            "country",
            "coordinates",
            "feature",
            "landmark",
            "poi",
            "region",
            "macro_region",
            "river",
            "road",
            "street",
            "station",
            "neighborhood",
            "district",
            "municipality",
            "county",
            "province",
            "state",
            "administrative_geometry",
        ]
        | None
    ) = Field(
        default=None,
        description=(
            "Optional canonical target type. Use administrative_geometry for "
            "a state, province, region, county, or other administrative boundary. "
            "Use only the exact listed enum values; do not invent aliases."
        ),
    )
    candidate_id: str | None = Field(default=None, max_length=200)

    # -------------------------------------------------------------------------
    @model_validator(mode="after")
    def require_query_or_target(self) -> "ResolveLocationInput":
        if not self.query and not self.target_id:
            raise ValueError("Either query or target_id is required.")
        return self


###############################################################################
class CapabilityDiscoveryInput(StrictToolInput):
    query: str | None = Field(default=None, max_length=300)
    capability_ids: list[str] = Field(default_factory=list, max_length=8)
    provider_id: str | None = Field(default=None, max_length=100)
    cursor: str | None = Field(default=None, max_length=200)
    limit: int = Field(default=12, ge=1, le=50)


###############################################################################
class ProviderLayerDiscoveryInput(StrictToolInput):
    provider_id: str = Field(min_length=1, max_length=100)
    query: str | None = Field(default=None, max_length=300)
    cursor: str | None = Field(default=None, max_length=200)
    limit: int = Field(default=20, ge=1, le=50)
    refresh: bool = False


###############################################################################
class DescribeCapabilityInput(StrictToolInput):
    capability_id: str = Field(min_length=1, max_length=200)


###############################################################################
class ExecuteCapabilityInput(StrictToolInput):
    capability_id: str = Field(min_length=1, max_length=200)
    operation: str | None = Field(default=None, max_length=80)
    temporal_mode: str | None = Field(
        default=None,
        max_length=40,
        description=(
            "Optional route temporal hint. The server binds the effective "
            "temporal scope from the compiled route."
        ),
    )
    location_ref: str | None = Field(default=None, max_length=200)
    evidence_refs: list[str] = Field(default_factory=list, max_length=16)
    radius_m: float | None = Field(default=None, gt=0, le=1_000_000)
    bbox: list[float] | None = Field(default=None, min_length=4, max_length=4)
    start_time_iso: str | None = Field(default=None, max_length=80)
    end_time_iso: str | None = Field(default=None, max_length=80)
    filters: dict[str, Any] = Field(default_factory=dict)
    arguments: dict[str, Any] = Field(default_factory=dict)


_SERVER_OWNED_EXECUTE_FIELDS = (
    "temporal_mode",
    "start_time_iso",
    "end_time_iso",
    "bbox",
    "radius_m",
    "latitude",
    "longitude",
)
# Record listings are pages; "records" is the most common model spelling.
_INSPECT_VIEW_ALIASES = {
    "records": "page",
    "rows": "page",
    "data": "sample",
    "summary": "statistics",
}


###############################################################################
class ExecuteCapabilityToolInput(StrictToolInput):
    """Model intent for execution; geography and time remain server-owned."""

    capability_id: str = Field(min_length=1, max_length=200)
    operation: str | None = Field(
        default=None,
        max_length=80,
        description="Operation name from describe_capability.",
    )
    location_ref: str | None = Field(
        default=None,
        max_length=200,
        description="Resolved place target_id.",
    )
    evidence_refs: list[str] = Field(
        default_factory=list,
        max_length=16,
        description="Stored evidence refs used as input.",
    )
    filters: dict[str, Any] = Field(
        default_factory=dict,
        description="Filter fields from describe_capability.",
    )
    arguments: dict[str, Any] = Field(
        default_factory=dict,
        description="Arguments from describe_capability.",
    )

    # -------------------------------------------------------------------------
    @model_validator(mode="before")
    @classmethod
    def _hoist_top_level_fields(cls, value: Any) -> Any:
        """Lift tool-level fields a model nested inside provider arguments.

        Weaker models write ``arguments: {location_ref: ...}``; the field is
        unambiguous, so normalize it instead of failing every call in a batch.
        """

        if not isinstance(value, dict):
            return value
        data: dict[str, Any] = dict(value)  # pyright: ignore[reportUnknownArgumentType]
        # Time and geography are bound from the validated route; a model
        # repeating them here would only fail validation for every call.
        for key in _SERVER_OWNED_EXECUTE_FIELDS:
            data.pop(key, None)
        nested = data.get("arguments")
        if not isinstance(nested, dict):
            return data
        remaining: dict[str, Any] = dict(nested)  # pyright: ignore[reportUnknownArgumentType]
        for key in ("location_ref", "operation", "evidence_refs", "filters"):
            if key in remaining and data.get(key) in (None, [], {}):
                data[key] = remaining.pop(key)
        data["arguments"] = remaining
        return data


###############################################################################
class EvidencePoint(StrictToolInput):
    lon: float = Field(ge=-180, le=180)
    lat: float = Field(ge=-90, le=90)


###############################################################################
class InspectEvidenceInput(StrictToolInput):
    evidence_ref: str = Field(min_length=1, max_length=200)
    view: Literal["metadata", "schema", "sample", "statistics", "page", "values_at"] = (
        Field(
            description=(
                "schema: field names; sample: first page of records; page: records "
                "(follow pagination.cursor); values_at: raster values at points."
            )
        )
    )

    # -------------------------------------------------------------------------
    @model_validator(mode="before")
    @classmethod
    def _alias_view(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        data: dict[str, Any] = dict(value)  # pyright: ignore[reportUnknownArgumentType]
        view = data.get("view")
        if isinstance(view, str):
            normalized = view.strip().casefold()
            data["view"] = _INSPECT_VIEW_ALIASES.get(normalized, normalized)
        return data

    fields: list[str] = Field(
        default_factory=list,
        max_length=32,
        description="Fields to return; empty means all.",
    )
    cursor: str | None = Field(
        default=None,
        max_length=200,
        description="pagination.cursor from the previous page view, to read the next page.",
    )
    limit: int = Field(
        default=INSPECT_PAGE_LIMIT,
        ge=1,
        le=INSPECT_PAGE_LIMIT,
        description="Records per page view; follow pagination.cursor for more.",
    )
    # Rank a record page by one field, so a top-k question needs no derived dataset.
    sort_by: str | None = Field(
        default=None,
        min_length=1,
        max_length=200,
        description="Rank records by an exact record_fields name, including any unit suffix.",
    )
    descending: bool = Field(
        default=True,
        description="Largest first; false for smallest first.",
    )
    points: list[EvidencePoint] = Field(
        default_factory=lambda: list[EvidencePoint](),
        max_length=20,
        description="values_at: points to read.",
    )

    # -------------------------------------------------------------------------
    @model_validator(mode="after")
    def _points_for_values_at(self) -> "InspectEvidenceInput":
        if self.view == "values_at" and not self.points:
            raise ValueError("values_at needs at least one point as {lon, lat}.")
        return self


###############################################################################
class AttributeFilterOperation(StrictToolInput):
    op: Literal["attribute_filter"]
    field: str = Field(min_length=1, max_length=200)
    operator: Literal["eq", "neq", "in", "contains", "gt", "gte", "lt", "lte"] = "eq"
    value: Any


###############################################################################
class TemporalFilterOperation(StrictToolInput):
    op: Literal["temporal_filter"]
    field: str = Field(default="timestamp", min_length=1, max_length=200)
    start: str | None = Field(default=None, max_length=80)
    end: str | None = Field(default=None, max_length=80)


###############################################################################
class SpatialFilterOperation(StrictToolInput):
    op: Literal["spatial_filter"]
    field: str = Field(default="geometry", min_length=1, max_length=200)
    center: EvidencePoint
    radius_km: float = Field(gt=0, le=20_000)


###############################################################################
class SortOperation(StrictToolInput):
    op: Literal["sort"]
    field: str = Field(min_length=1, max_length=200)
    descending: bool = Field(
        default=True,
        description="Largest first; false for smallest first.",
    )


###############################################################################
class LimitOperation(StrictToolInput):
    op: Literal["limit"]
    value: int = Field(ge=1, le=10_000)


###############################################################################
class FieldProjectionOperation(StrictToolInput):
    op: Literal["field_projection"]
    fields: list[str] = Field(min_length=1, max_length=64)


###############################################################################
class AggregateOperation(StrictToolInput):
    op: Literal["aggregate"]
    field: str = Field(min_length=1, max_length=200)
    group_by: str = Field(min_length=1, max_length=200)
    metric: Literal["sum", "count", "mean", "max", "min"] = "sum"


###############################################################################
class GridAggregateOperation(StrictToolInput):
    op: Literal["grid_aggregate"]
    cell_size_deg: float = Field(ge=0.1, le=10)
    value_field: str | None = Field(default=None, max_length=200)
    order_by: Literal["count", "sum", "mean", "max"] = "count"

    # -------------------------------------------------------------------------
    @model_validator(mode="after")
    def _value_field_for_order(self) -> "GridAggregateOperation":
        if self.order_by != "count" and not self.value_field:
            raise ValueError("value_field is required unless order_by is count.")
        return self


###############################################################################
class DistanceFromOperation(StrictToolInput):
    """Add each located record's geodesic distance_km from a resolved location."""

    op: Literal["distance_from"]
    location_ref: str = Field(min_length=1, max_length=200)


###############################################################################
class CountryTagOperation(StrictToolInput):
    """Add each located record's ISO alpha-2 country code as country_iso2."""

    op: Literal["country_tag"]


###############################################################################
class AreaOperation(StrictToolInput):
    """Add each polygon record's geodesic area_km2."""

    op: Literal["area"]
    ref: str | None = Field(
        default=None,
        max_length=200,
        description="Only the records of this input ref; omitted, every record.",
    )


###############################################################################
class BufferOperation(StrictToolInput):
    """Replace located records with polygon buffer zones of distance_km around them."""

    op: Literal["buffer"]
    distance_km: float = Field(gt=0, le=500)
    ref: str | None = Field(
        default=None,
        max_length=200,
        description="Only the records of this input ref; omitted, every record.",
    )
    location_ref: str | None = Field(
        default=None,
        max_length=200,
        description=(
            "Buffer the resolved point (target_id). For a boundary use polygon ref. The zone "
            "becomes an input named by this target_id for spatial_join or overlay."
        ),
    )

    # -------------------------------------------------------------------------
    @model_validator(mode="after")
    def _one_input(self) -> "BufferOperation":
        if self.ref and self.location_ref:
            raise ValueError("Give ref or location_ref, not both.")
        return self


###############################################################################
class SpatialJoinOperation(StrictToolInput):
    """join_ref records within/intersecting/within distance_km of each target_ref record."""

    op: Literal["spatial_join"]
    target_ref: str = Field(min_length=1, max_length=200)
    join_ref: str = Field(min_length=1, max_length=200)
    predicate: Literal["within", "intersects", "within_distance"] = "within"
    mode: Literal["count", "attach", "filter"] = "count"
    distance_km: float | None = Field(default=None, gt=0, le=500)

    # -------------------------------------------------------------------------
    @model_validator(mode="after")
    def _distance_for_within_distance(self) -> "SpatialJoinOperation":
        if (self.predicate == "within_distance") != (self.distance_km is not None):
            raise ValueError(
                "distance_km is required with, and only with, predicate within_distance."
            )
        return self


###############################################################################
class OverlayOperation(StrictToolInput):
    """Polygon overlay; right_ref must hold polygons, never points."""

    op: Literal["overlay"]
    left_ref: str = Field(min_length=1, max_length=200)
    right_ref: str = Field(min_length=1, max_length=200)
    kind: Literal["intersection", "union", "difference", "clip"] = "intersection"


EvidenceOperation = Annotated[
    AttributeFilterOperation
    | TemporalFilterOperation
    | SpatialFilterOperation
    | SortOperation
    | LimitOperation
    | FieldProjectionOperation
    | AggregateOperation
    | GridAggregateOperation
    | DistanceFromOperation
    | CountryTagOperation
    | AreaOperation
    | BufferOperation
    | SpatialJoinOperation
    | OverlayOperation,
    Field(discriminator="op"),
]


###############################################################################
class TransformEvidenceInput(StrictToolInput):
    evidence_refs: list[str] = Field(default_factory=list, max_length=8)
    operations: list[EvidenceOperation] = Field(min_length=1, max_length=8)

    # -------------------------------------------------------------------------
    @model_validator(mode="after")
    def _has_input(self) -> "TransformEvidenceInput":
        if not self.evidence_refs and not any(
            isinstance(item, BufferOperation) and item.location_ref
            for item in self.operations
        ):
            raise ValueError(
                "evidence_refs is required unless a buffer operation names a location_ref."
            )
        return self


###############################################################################
class MeasureGeospatialInput(StrictToolInput):
    """Deterministic measurements over resolved location references."""

    operation: Literal["distance", "extent", "country_of"] = Field(
        description=(
            "distance: pairwise WGS84 geodesic distance and initial bearing "
            "(needs two or more locations); extent: bounding box, centre, "
            "width, height and area; country_of: ISO country containing "
            "each location's point."
        )
    )
    location_refs: list[str] = Field(
        min_length=1,
        max_length=10,
        description="Exact resolved location references (target_id values).",
    )


###############################################################################
class SearchConversationHistoryInput(StrictToolInput):
    """Bounded recall of original messages from the active conversation."""

    query: str = Field(min_length=1, max_length=300)
    before_turn_index: int | None = Field(default=None, ge=0)
    cursor: str | None = Field(default=None, max_length=200)
    limit: int = Field(default=8, ge=1, le=50)


# Keep the shorter spelling available to composition code while retaining a
# descriptive schema/class name in generated tool definitions.


###############################################################################
class ApplyMapPlanInput(StrictToolInput):
    actions: list[MapAction] = Field(min_length=1, max_length=32)


###############################################################################
def _require_route_fields(schema: dict[str, Any]) -> None:
    # Demand these choices on the wire, while retaining defaults when internal
    # code constructs a route or validates a legacy provider's arguments.
    fields = ["location_mode", "capability_queries"]
    schema["required"] = [*schema.get("required", []), *fields]
    properties = schema["properties"]
    properties["location_mode"].pop("default", None)
    properties["secondary_domains"]["description"] = (
        "Every other kind of work the request also needs, or [] when there is none."
    )
    properties["capability_queries"]["description"] = (
        "Distinct dataset search concepts for new provider data, or [] when none is requested."
    )


###############################################################################
class RouteRequestInput(CapabilityRoute):
    """Routing fields the model states explicitly, even when empty or none."""

    model_config = ConfigDict(json_schema_extra=_require_route_fields)


__all__ = [
    "ApplyMapPlanInput",
    "CapabilityDiscoveryInput",
    "DescribeCapabilityInput",
    "ExecuteCapabilityInput",
    "ExecuteCapabilityToolInput",
    "EvidenceOperation",
    "InspectEvidenceInput",
    "MeasureGeospatialInput",
    "ProviderLayerDiscoveryInput",
    "ResolveLocationInput",
    "RouteRequestInput",
    "SearchConversationHistoryInput",
    "TransformEvidenceInput",
]

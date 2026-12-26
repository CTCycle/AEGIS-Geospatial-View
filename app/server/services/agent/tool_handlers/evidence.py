"""Native evidence inspection and transformation handlers."""

from __future__ import annotations

import json
import math
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from server.common.identifiers import location_ref_matches
from server.common.typing import (
    is_json_array,
    is_json_object,
    json_array,
    json_object,
    with_nested_scalars,
)
from server.domain.agent.capability_route import AgentRunState
from server.domain.agent.decision import ResolvedLocation
from server.domain.agent.evidence import AgentEvidenceSummary
from server.domain.agent.map_plan import PLACE_BUFFER_CAPABILITY_ID
from server.domain.agent.tool_result import (
    INSPECT_PAGE_LIMIT,
    ToolExecutionError,
    ToolExecutionMetadata,
    ToolResult,
)
from server.repositories.agent_evidence import (
    AgentEvidenceRepository,
    create_evidence_async,
)
from server.services.agent.completion import RASTER_ONLY_CODE, needs_numeric_values
from server.services.agent.tool_definitions import (
    InspectEvidenceInput,
    TransformEvidenceInput,
)
from server.services.geospatial.api_service import (
    GeospatialApiServiceError,
    GeospatialCapabilityNotFoundError,
    GeospatialSampleUnavailableError,
    GeospatialUnsupportedTileError,
)
from shapely.geometry import mapping, shape

from server.services.geospatial import geometry_ops
from server.services.geospatial.land_mask import country_at
from server.services.geospatial.spatial_constraints import geodesic_distance_m

# An input this many times a resolved place's extent is a parent unit of it.
_ENCLOSING_AREA_RATIO = 4.0

# Coordinate-only result points that receive a reverse-geocoded nearest place
# name, in result order. Nominatim allows one request per second.
MAX_PLACE_LABELS = 10

PlaceLabeler = Callable[[float, float], Awaitable[str | None]]
# Reads a raster capability's legend value at one point:
# (capability_id, lon, lat, z, time, *, legend) -> sample payload.
RasterSampler = Callable[..., Awaitable[dict[str, Any]]]

# Zoom at which values_at reads raster imagery; the sampler clamps it to the
# layer's maximum zoom. Fine enough for local values, one tile per area.
VALUES_AT_ZOOM = 8
# Capability errors that leave every point unreadable, not just one.
_UNSAMPLEABLE_ERRORS = (
    GeospatialCapabilityNotFoundError,
    GeospatialSampleUnavailableError,
    GeospatialUnsupportedTileError,
)


###############################################################################
class EvidenceToolHandler:
    # -------------------------------------------------------------------------
    def __init__(
        self,
        *,
        repository: AgentEvidenceRepository,
        place_labeler: PlaceLabeler | None = None,
        raster_sampler: RasterSampler | None = None,
    ) -> None:
        self.repository = repository
        self.place_labeler = place_labeler
        self.raster_sampler = raster_sampler

    # -------------------------------------------------------------------------
    async def inspect(
        self,
        request: InspectEvidenceInput,
        state: AgentRunState,
    ) -> ToolResult:
        started = time.perf_counter()
        if request.evidence_ref not in state.evidence_refs:
            return _failure(
                tool_name="inspect_evidence",
                code="unknown_evidence",
                message=(
                    "The evidence reference is not part of the current state. Valid references: "
                    + (
                        ", ".join(state.evidence_refs[-8:])
                        or "none; answer from the working state."
                    )
                ),
                recovery="choose_alternate_tool",
                started=started,
            )
        item = self.repository.get_payload(
            request.evidence_ref,
            conversation_id=state.conversation_id,
        )
        if item is None:
            return _failure(
                tool_name="inspect_evidence",
                code="unknown_evidence",
                message="The evidence reference is unavailable.",
                recovery="choose_alternate_tool",
                started=started,
            )
        summary, raw = item
        if summary.status == "failed":
            return _failure(
                tool_name="inspect_evidence",
                code="failed_evidence",
                message="The requested evidence is marked as failed.",
                recovery="replan",
                started=started,
            )
        payload = _decode_json(raw)
        if request.view == "values_at":
            return await self._values_at(request, summary, payload, started)
        records = _records_from_payload(payload)
        if request.cursor and not request.cursor.strip().isdigit():
            # A cursor that silently restarted at page 0 would loop a paging model.
            return _failure(
                tool_name="inspect_evidence",
                code="invalid_cursor",
                message="The cursor must be the pagination.cursor of a previous page.",
                recovery="correct_arguments",
                started=started,
            )
        if request.sort_by and not any(
            _properties(item).get(request.sort_by) is not None for item in records
        ):
            # Sorting on an absent field would return the records unranked,
            # and a "deepest" read off that page would be wrong.
            fields = sorted({key for item in records for key in _properties(item)})
            return _failure(
                tool_name="inspect_evidence",
                code="unknown_sort_field",
                message=(
                    f"No record has the field {request.sort_by!r}. Sort by one of: "
                    + (", ".join(fields[:40]) or "none (the evidence has no records)")
                ),
                recovery="correct_arguments",
                started=started,
            )
        data = _inspect_payload(
            payload,
            view=request.view,
            fields=request.fields,
            cursor=request.cursor,
            limit=request.limit,
            sort_by=request.sort_by,
            descending=request.descending,
        )
        capability_id, coverage = _inherited_assessment(
            [
                {
                    **summary.provenance,
                    **{
                        key: summary.summary[key]
                        for key in ("coverage", "query")
                        if key in summary.summary
                    },
                }
            ]
        )
        return ToolResult(
            call_id="handler-call",
            tool_name="inspect_evidence",
            status="success",
            summary=f"Inspected evidence using the {request.view} view.",
            data={
                "evidence_ref": request.evidence_ref,
                "view": request.view,
                "result": data,
                "source_summary": summary.summary,
            },
            evidence_refs=[request.evidence_ref],
            metadata=ToolExecutionMetadata(
                capability_id=capability_id,
                duration_ms=max(0, int((time.perf_counter() - started) * 1000)),
                evidence_refs=[request.evidence_ref],
                coverage=coverage,
            ),
        )

    # -------------------------------------------------------------------------
    async def _values_at(
        self,
        request: InspectEvidenceInput,
        summary: AgentEvidenceSummary,
        payload: Any,
        started: float,
    ) -> ToolResult:
        """Read the legend value of raster imagery evidence at each point."""

        capability_id = str(summary.provenance.get("capability_id") or "").strip()
        if summary.kind != "raster_descriptor" or not capability_id:
            return _failure(
                tool_name="inspect_evidence",
                code="unsupported_view",
                message="values_at reads raster imagery evidence; use page or statistics for records.",
                recovery="correct_arguments",
                started=started,
            )
        if self.raster_sampler is None:
            return _failure(
                tool_name="inspect_evidence",
                code="sampling_unavailable",
                message="Raster values cannot be read in this runtime.",
                recovery="choose_alternate_tool",
                started=started,
            )
        descriptor = json_object(payload)
        render = json_object(descriptor.get("render"))
        legend = next(
            (
                value
                for value in (descriptor.get("legend"), render.get("legend"))
                if is_json_object(value)
            ),
            None,
        )
        layer_time = next(
            (
                value.strip()
                for value in (
                    render.get("time"),
                    render.get("default_time"),
                    descriptor.get("time"),
                    descriptor.get("default_time"),
                )
                if isinstance(value, str) and value.strip()
            ),
            None,
        )
        points: list[dict[str, Any]] = []
        sampled: dict[str, Any] = {}
        for point in request.points:
            entry: dict[str, Any] = {
                "lon": round(point.lon, 5),
                "lat": round(point.lat, 5),
            }
            try:
                sampled = await self.raster_sampler(
                    capability_id,
                    point.lon,
                    point.lat,
                    VALUES_AT_ZOOM,
                    layer_time,
                    legend=legend,
                )
            except _UNSAMPLEABLE_ERRORS as exc:
                return _failure(
                    tool_name="inspect_evidence",
                    code="no_legend",
                    message=f"{exc} Its values cannot be read; describe the imagery instead.",
                    recovery="choose_alternate_tool",
                    started=started,
                )
            except GeospatialApiServiceError as exc:
                points.append({**entry, "value": None, "error": str(exc)[:160]})
                continue
            sample = sampled.get("sample")
            if is_json_object(sample):
                entry.update(value=sample.get("value"), label=sample.get("label"))
            else:
                entry.update(value=None, label=None, no_data=True)
            points.append(entry)
        failed = sum("error" in item for item in points)
        if failed == len(points):
            return _failure(
                tool_name="inspect_evidence",
                code="sampling_failed",
                message="No point could be read from the imagery: "
                + str(points[0]["error"]),
                recovery="choose_alternate_tool",
                started=started,
            )
        units = sampled.get("units") if isinstance(sampled.get("units"), str) else None
        return ToolResult(
            call_id="handler-call",
            tool_name="inspect_evidence",
            status="partial" if failed else "success",
            summary=f"Read raster values at {len(points) - failed} of {len(points)} points.",
            data={
                "evidence_ref": request.evidence_ref,
                "view": request.view,
                "result": {
                    "capability_id": capability_id,
                    "time": sampled.get("time"),
                    "z": sampled.get("z"),
                    "legend_title": sampled.get("legend_title"),
                    "units": units,
                    "kind": sampled.get("kind"),
                    "points": points,
                },
                "source_summary": summary.summary,
            },
            evidence_refs=[request.evidence_ref],
            metadata=ToolExecutionMetadata(
                capability_id=capability_id,
                duration_ms=max(0, int((time.perf_counter() - started) * 1000)),
                evidence_refs=[request.evidence_ref],
                units={"value": units} if units else {},
            ),
        )

    # -------------------------------------------------------------------------
    async def transform(
        self,
        request: TransformEvidenceInput,
        state: AgentRunState,
    ) -> ToolResult:
        started = time.perf_counter()
        refs = list(dict.fromkeys(request.evidence_refs))
        if any(ref not in state.evidence_refs for ref in refs):
            return _failure(
                tool_name="transform_evidence",
                code="unknown_evidence",
                message=(
                    "One or more evidence references are not in the current state. "
                    f"Known: {', '.join(state.evidence_refs[-8:]) or 'none'}."
                ),
                recovery="choose_alternate_tool",
                started=started,
            )
        records: list[dict[str, Any]] = []
        parents: list[dict[str, Any]] = []
        operations = [
            operation.model_dump(mode="python") for operation in request.operations
        ]
        for operation in operations:
            center = operation.get("center")
            if operation.get("op") == "spatial_filter" and isinstance(center, dict):
                operation["center"] = [center["lon"], center["lat"]]
        # A buffer around a resolved place makes that place an input of its
        # own, named by its target_id for joins and overlays.
        place_inputs: list[str] = []
        for operation in operations:
            reference = str(operation.get("location_ref") or "")
            if operation.get("op") != "buffer" or not reference:
                continue
            location = _resolved_location(state, reference)
            if location is None:
                return _failure(
                    tool_name="transform_evidence",
                    code="invalid_transform",
                    message=(
                        "buffer location_ref needs the exact target_id of a resolved "
                        f"location ({', '.join(state.location_refs) or 'none resolved'})."
                    ),
                    recovery="correct_arguments",
                    started=started,
                )
            operation["ref"] = reference
            if reference not in place_inputs:
                place_inputs.append(reference)
                records.append(_place_record(location, reference))
        tag_inputs = len(refs) + len(place_inputs) > 1 or any(
            operation.get("ref") for operation in operations
        )
        for ref in refs:
            item = self.repository.get_payload(
                ref,
                conversation_id=state.conversation_id,
            )
            if item is None:
                return _failure(
                    tool_name="transform_evidence",
                    code="unknown_evidence",
                    message="One or more evidence references are unavailable.",
                    recovery="choose_alternate_tool",
                    started=started,
                )
            summary, raw = item
            if summary.kind == "raster_descriptor":
                if needs_numeric_values(state):
                    return _failure(
                        tool_name="transform_evidence",
                        code=RASTER_ONLY_CODE,
                        message=(
                            "The matching source is map imagery only: it has no point or "
                            "numeric records, so the requested values could not be computed. "
                            "The imagery layer can be shown on the map instead."
                        ),
                        recovery="terminal",
                        started=started,
                    )
                return _failure(
                    tool_name="transform_evidence",
                    code=RASTER_ONLY_CODE,
                    message="This evidence is raster imagery with no records to transform. Show it with apply_map_plan instead.",
                    recovery="choose_alternate_tool",
                    started=started,
                )
            if summary.status == "failed":
                return _failure(
                    tool_name="transform_evidence",
                    code="failed_evidence",
                    message="Failed evidence cannot be transformed.",
                    recovery="replan",
                    started=started,
                )
            parents.append(
                {
                    "provider": summary.provenance.get("provider_id")
                    or summary.provenance.get("provider"),
                    **summary.provenance,
                    **{
                        key: summary.summary[key]
                        for key in (
                            "coverage",
                            "units",
                            "observation_time",
                            "value_kind",
                            "query",
                        )
                        if key in summary.summary
                    },
                }
            )
            parent_records = _records_from_payload(_decode_json(raw))
            if tag_inputs:
                # Keep each record's origin so combined sets stay comparable.
                place = json_object(summary.summary.get("query")).get(
                    "resolved_location"
                )
                for record in parent_records:
                    _properties(record)["source_ref"] = ref
                    if place:
                        _properties(record)["source_place"] = place
            records.extend(parent_records)
        records, outside_scope = _within_requested_country(records, state)
        ref_error = _pairwise_ref_error(operations, [*refs, *place_inputs])
        if ref_error is not None:
            return _failure(
                tool_name="transform_evidence",
                code="invalid_transform",
                message=ref_error,
                recovery="correct_arguments",
                started=started,
            )
        for operation in operations:
            if operation.get("op") != "distance_from":
                continue
            reference = str(operation.get("location_ref") or "")
            location = _resolved_location(state, reference)
            if location is None:
                return _failure(
                    tool_name="transform_evidence",
                    code="invalid_transform",
                    message="distance_from needs the exact target_id of a resolved location.",
                    recovery="correct_arguments",
                    started=started,
                )
            operation["center"] = [location.longitude, location.latitude]
        enclosing = _enclosing_area_buffer_error(records, operations, state)
        if enclosing is not None:
            return _failure(
                tool_name="transform_evidence",
                code="invalid_transform",
                message=enclosing,
                recovery="correct_arguments",
                started=started,
            )
        transformed, error = _apply_operations(records, operations)
        if error is not None:
            return _failure(
                tool_name="transform_evidence",
                code="invalid_transform",
                message=error,
                recovery="correct_arguments",
                started=started,
            )
        status = "success" if transformed else "valid_empty"
        truncated_from = _count_cut_by_limit(records, operations)
        labelled = await self._label_places(transformed)
        shapes = [
            geometry
            for item in transformed
            if (geometry := geometry_ops.record_geometry(item)) is not None
        ]
        bbox = geometry_ops.extent_bbox(
            [part.bounds for item in shapes for part in geometry_ops.parts(item)]
        )
        value_fields = sorted(
            {
                key
                for item in transformed
                for key, value in _properties(item).items()
                if _numeric(value) is not None
            }
        )
        unlocated = sum(geometry_ops.record_geometry(item) is None for item in records)
        capability_id, coverage = _inherited_assessment(parents)
        if place_inputs and not refs:
            capability_id = PLACE_BUFFER_CAPABILITY_ID
        provenance: dict[str, Any] = {
            "operation_count": len(request.operations),
            "parents": parents,
            "coverage": coverage,
            "capability_id": capability_id,
        }
        geometry_kinds = [
            str(item["op"]) for item in operations if item.get("op") in _GEOMETRY_OPS
        ]
        geometry_operations = [
            step
            for item in operations
            if item.get("op") in _GEOMETRY_OPS
            for step in _performed_geometry_steps(item)
        ]
        if geometry_kinds:
            # Derived areas, joins and overlays name the operations and the
            # result's footprint so a point location is never read as an area.
            provenance["geometry_ops"] = geometry_kinds
            provenance["footprint_basis"] = (
                "polygon"
                if any(geometry_ops.is_polygonal(item) for item in shapes)
                else "point"
            )
        if len(parents) == 1:
            provenance.update(
                {
                    key: parents[0][key]
                    for key in (
                        "provider",
                        "provider_id",
                        "units",
                        "observation_time",
                        "value_kind",
                    )
                    if key in parents[0]
                }
            )
        evidence = await create_evidence_async(
            self.repository,
            conversation_id=state.conversation_id,
            run_id=state.run_id,
            kind="derived",
            media_type="application/json",
            status="available" if transformed else "valid_empty",
            payload={"features": transformed},
            summary={
                "record_count": len(transformed),
                "parent_count": len(refs),
                "bbox": bbox,
                "located_record_count": len(shapes),
                "place_labelled_count": labelled,
                "excluded_outside_scope_count": outside_scope,
                "value_fields": value_fields,
                "map_eligibility": "renderable" if shapes else "not_renderable",
            },
            provenance=provenance,
            parent_evidence_ids=refs,
        )
        evidence_ref = str(evidence.evidence_id)
        state.evidence_refs.append(evidence_ref)
        # A join keeps the records it matched nothing to; say how many did
        # match and show those first, or the preview reads as "no match". An
        # order set by a later operation is kept.
        joined = [item for item in transformed if _properties(item).get("joined_count")]
        is_join = any("joined_count" in _properties(item) for item in transformed)
        shown_first = (
            sorted(
                transformed, key=lambda item: not _properties(item).get("joined_count")
            )
            if is_join and request.operations[-1].op == "spatial_join"
            else transformed
        )
        return ToolResult(
            call_id="handler-call",
            tool_name="transform_evidence",
            status=status,
            summary=f"Created derived evidence with {len(transformed)} records"
            + (f", {len(joined)} of them matched by the join." if is_join else "."),
            data={
                "record_count": len(transformed),
                "parent_refs": refs,
                **(
                    {"capability_id": capability_id}
                    if place_inputs and not refs
                    else {}
                ),
                "truncated_from": truncated_from,
                "preview": [_preview(item) for item in shown_first[:5]],
                **({"joined_record_count": len(joined)} if is_join else {}),
                "located_record_count": len(shapes),
                "unlocated_record_count": unlocated,
                "place_labelled_count": labelled,
                "excluded_outside_scope_count": outside_scope,
                "parent_coverage": [parent.get("coverage") for parent in parents],
                "parent_capability_ids": [
                    str(parent.get("capability_id") or "") for parent in parents
                ],
            },
            evidence_refs=[evidence_ref],
            metadata=ToolExecutionMetadata(
                capability_id=capability_id,
                duration_ms=max(0, int((time.perf_counter() - started) * 1000)),
                evidence_refs=[evidence_ref],
                coverage=coverage,
                units=_shared_units(parents),
                geometry_operations=geometry_operations,
            ),
        )

    # -------------------------------------------------------------------------
    async def _label_places(self, records: list[dict[str, Any]]) -> int:
        """Attach nearest place names to the leading coordinate-only points."""
        if self.place_labeler is None:
            return 0
        labelled = 0
        candidates = [
            item
            for item in records
            if _properties(item).get("label_kind") == "coordinates"
        ]
        for item in candidates[:MAX_PLACE_LABELS]:
            point = _record_point(item)
            if point is None:
                continue
            label = await self.place_labeler(point[1], point[0])
            if label:
                properties = _properties(item)
                properties["place_label"] = label
                properties["label_kind"] = "nearest_reverse_geocoded"
                labelled += 1
        return labelled


###############################################################################
def _within_requested_country(
    records: list[dict[str, Any]], state: AgentRunState
) -> tuple[list[dict[str, Any]], int]:
    """Drop located records that lie in another country than the requested one.

    A ranking for one country must not admit neighbouring land that the
    sampled bounding box happens to cover. Offshore points have no country
    and stay; only a different country excludes a record.
    """

    targets = state.goal.target_ids if state.goal is not None else []
    locations = [
        location
        for key, location in state.location_refs.items()
        if any(
            location_ref_matches(str(target), str(key), location.label)
            for target in targets
        )
    ]
    if len(locations) != 1 or locations[0].location_type != "country":
        return records, 0
    code = country_at(locations[0].longitude, locations[0].latitude)
    if code is None:
        return records, 0
    kept: list[dict[str, Any]] = []
    for record in records:
        point = _record_point(record)
        if (
            point is None
            or (found := country_at(point[0], point[1])) is None
            or found == code
        ):
            kept.append(record)
    return kept, len(records) - len(kept)


###############################################################################
def _decode_json(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError, json.JSONDecodeError:
        return {"byte_size": len(raw)}


###############################################################################
def _records_from_payload(payload: Any) -> list[dict[str, Any]]:
    if is_json_object(payload):
        for key in ("records", "features", "items", "data"):
            value = payload.get(key)
            if is_json_array(value):
                return [item for item in value if is_json_object(item)]
        return [with_nested_scalars(payload)]
    return (
        [item for item in payload if is_json_object(item)]
        if is_json_array(payload)
        else []
    )


###############################################################################
def _inspect_payload(
    payload: Any,
    *,
    view: str,
    fields: list[str],
    cursor: str | None,
    limit: int,
    sort_by: str | None = None,
    descending: bool = True,
) -> dict[str, Any]:
    records = _records_from_payload(payload)
    if sort_by:
        # Rank before projecting so the sort field need not be returned.
        present = [
            item for item in records if _properties(item).get(sort_by) is not None
        ]
        missing = [item for item in records if _properties(item).get(sort_by) is None]
        present.sort(
            key=lambda item: _sort_key(_properties(item).get(sort_by)),
            reverse=descending,
        )
        records = present + missing
    if fields:
        records = [
            {key: properties[key] for key in fields if key in properties}
            for properties in (_properties(item) for item in records)
        ]
    if view == "metadata":
        return {
            "type": type(payload).__name__,
            "keys": list(payload)[:100] if is_json_object(payload) else [],
            "record_count": len(records),
        }
    if view == "schema":
        return {
            "fields": sorted({key for item in records for key in item}),
            "record_count": len(records),
        }
    if view == "statistics":
        statistics: dict[str, Any] = {}
        for key in sorted({key for item in records for key in _properties(item)}):
            values: list[float] = []
            for item in records:
                raw_value = _properties(item).get(key)
                if isinstance(raw_value, (int, float)) and not isinstance(
                    raw_value, bool
                ):
                    values.append(float(raw_value))
            if values:
                statistics[key] = {
                    "min": min(values),
                    "max": max(values),
                    "count": len(values),
                    "mean": sum(values) / len(values),
                    "argmax": _compact_record(
                        max(
                            (
                                item
                                for item in records
                                if _numeric(_properties(item).get(key)) is not None
                            ),
                            key=lambda item: float(_properties(item)[key]),
                        )
                    ),
                    "argmin": _compact_record(
                        min(
                            (
                                item
                                for item in records
                                if _numeric(_properties(item).get(key)) is not None
                            ),
                            key=lambda item: float(_properties(item)[key]),
                        )
                    ),
                }
        return {"statistics": statistics, "record_count": len(records)}
    start = int(cursor.strip()) if cursor and cursor.strip().isdigit() else 0
    page = records[start : start + max(1, min(limit, INSPECT_PAGE_LIMIT))]
    next_cursor = start + len(page)
    return {
        "records": page,
        "pagination": {
            "cursor": str(next_cursor) if next_cursor < len(records) else None,
            "total": len(records),
        },
    }


###############################################################################
def _count_cut_by_limit(
    records: list[dict[str, Any]], operations: list[dict[str, Any]]
) -> int | None:
    """Records that existed when a ``limit`` operation cut the set, if it cut."""

    index = next(
        (i for i, item in enumerate(operations) if item.get("op") == "limit"), None
    )
    if index is None:
        return None
    before, error = _apply_operations(records, operations[:index])
    cap = operations[index].get("value")
    return (
        len(before)
        if error is None and isinstance(cap, int) and len(before) > cap
        else None
    )


###############################################################################
def _performed_geometry_steps(operation: dict[str, Any]) -> list[str]:
    """The geometry steps one operation stands for.

    A within-distance join buffers its target first, so it completes a request
    planned as a buffer followed by a join.
    """

    if operation["op"] == "overlay":
        return [str(operation["kind"])]
    if (
        operation["op"] == "spatial_join"
        and operation.get("predicate") == "within_distance"
    ):
        return ["buffer", "spatial_join"]
    return [str(operation["op"])]


###############################################################################
_GEOMETRY_OPS = frozenset({"area", "buffer", "spatial_join", "overlay"})
_PAIRWISE_REF_FIELDS = {
    "spatial_join": ("target_ref", "join_ref"),
    "overlay": ("left_ref", "right_ref"),
}


###############################################################################
def _pairwise_ref_error(
    operations: list[dict[str, Any]], refs: list[str]
) -> str | None:
    """Joins and overlays relate two distinct inputs; a scoped op names one."""

    for operation in operations:
        scope = str(operation.get("ref") or "")
        if scope and scope not in refs:
            return (
                f"{operation['op']} ref must be one of the inputs ({', '.join(refs)})."
            )
        fields = _PAIRWISE_REF_FIELDS.get(str(operation.get("op") or ""))
        if fields is None:
            continue
        first, second = (str(operation.get(field) or "") for field in fields)
        if first == second or first not in refs or second not in refs:
            return (
                f"{operation['op']} needs {fields[0]} and {fields[1]} to be two different "
                f"refs listed in evidence_refs ({', '.join(refs)})."
            )
    return None


###############################################################################
def _resolved_location(state: AgentRunState, reference: str) -> ResolvedLocation | None:
    return next(
        (
            item
            for key, item in state.location_refs.items()
            if reference and location_ref_matches(reference, str(key), item.label)
        ),
        None,
    )


###############################################################################
def _enclosing_area_buffer_error(
    records: list[dict[str, Any]],
    operations: list[dict[str, Any]],
    state: AgentRunState,
) -> str | None:
    """Refuse buffering an area that encloses a resolved place many times over.

    "5 km around Lausanne" buffered from the Vaud canton polygon draws the
    canton, not Lausanne. An input area that contains a resolved place and is
    far larger than that place is a parent unit; the place itself is meant.
    """

    for operation in operations:
        if operation.get("op") != "buffer" or operation.get("location_ref"):
            continue
        scope = str(operation.get("ref") or "")
        for record in records:
            if scope and _properties(record).get("source_ref") != scope:
                continue
            geometry = json_object(record.get("geometry"))
            if geometry.get("type") not in {"Polygon", "MultiPolygon"}:
                continue
            try:
                west, south, east, north = shape(geometry).bounds
            except ValueError, TypeError, AttributeError:
                continue
            area = (east - west) * (north - south)
            for key, location in state.location_refs.items():
                bbox = location.bbox
                if not bbox or len(bbox) != 4:
                    continue
                place_area = (bbox[2] - bbox[0]) * (bbox[3] - bbox[1])
                if (
                    place_area > 0
                    and west <= location.longitude <= east
                    and south <= location.latitude <= north
                    and area > _ENCLOSING_AREA_RATIO * place_area
                ):
                    name = _properties(record).get("name") or "the input area"
                    return (
                        f"The buffer input '{name}' encloses {location.label} and is "
                        "far larger than it, so its buffer would not be around that "
                        f"place. Buffer the place itself with location_ref='{key}'."
                    )
    return None


###############################################################################
def _place_record(location: ResolvedLocation, reference: str) -> dict[str, Any]:
    """A place buffer starts at its resolved point. Geocoder bounds frame a view."""

    return {
        "type": "Feature",
        "geometry": {
            "type": "Point",
            "coordinates": [location.longitude, location.latitude],
        },
        "properties": {"name": location.label, "source_ref": reference},
    }


###############################################################################
def _geometry_operation(
    records: list[dict[str, Any]], operation: dict[str, Any]
) -> list[dict[str, Any]]:
    scope = str(operation.get("ref") or "")
    if scope and str(operation.get("op")) in {"area", "buffer"}:
        # A single-input operation scoped to one input leaves the others as they are.
        selected = [
            item for item in records if _properties(item).get("source_ref") == scope
        ]
        if not selected:
            raise geometry_ops.GeometryOperationError(
                f"No located records come from input '{scope}'."
            )
        others = [
            item for item in records if _properties(item).get("source_ref") != scope
        ]
        return [
            *_geometry_operation(selected, {**operation, "ref": None}),
            *others,
        ]
    op = str(operation.get("op"))
    if op == "area":
        if records and not any(
            geometry_ops.is_polygonal(geometry_ops.record_geometry(item))
            for item in records
        ):
            raise geometry_ops.GeometryOperationError(
                "Area requires polygon footprints."
            )
        return [geometry_ops.with_area(item, _properties) for item in records]
    if op == "buffer":
        distance = float(operation["distance_km"])
        shapes = [geometry_ops.record_geometry(item) for item in records]
        geometry_ops.check_bounds(shapes)
        buffered: list[dict[str, Any]] = []
        for item, geometry in zip(records, shapes, strict=True):
            if geometry is None:
                continue
            item["geometry"] = mapping(geometry_ops.buffer_km(geometry, distance))
            item.setdefault("type", "Feature")
            _properties(item)["buffer_km"] = distance
            buffered.append(geometry_ops.with_area(item, _properties))
        return buffered
    first_field, second_field = _PAIRWISE_REF_FIELDS[op]
    first = [
        item
        for item in records
        if _properties(item).get("source_ref") == operation[first_field]
    ]
    second = [
        item
        for item in records
        if _properties(item).get("source_ref") == operation[second_field]
    ]
    if op == "spatial_join":
        if operation.get("predicate") == "within_distance" and any(
            _properties(item).get("buffer_km") == operation.get("distance_km")
            for item in (*first, *second)
        ):
            # Buffering and then joining by the same distance searches twice as far.
            raise geometry_ops.GeometryOperationError(
                f"An input is already buffered by {operation['distance_km']} km, so "
                "within_distance would count that distance twice. Join the zones with "
                "predicate intersects, or drop the buffer and keep within_distance."
            )
        return geometry_ops.spatial_join(
            first,
            second,
            predicate=str(operation.get("predicate") or "within"),
            mode=str(operation.get("mode") or "count"),
            distance_km=operation.get("distance_km"),
            properties=_properties,
        )
    return geometry_ops.overlay(
        first,
        second,
        kind=str(operation.get("kind") or "intersection"),
        properties=_properties,
    )


###############################################################################
def _apply_operations(
    records: list[dict[str, Any]], operations: list[dict[str, Any]]
) -> tuple[list[dict[str, Any]], str | None]:
    allowed = {
        "attribute_filter",
        "temporal_filter",
        "spatial_filter",
        "sort",
        "limit",
        "field_projection",
        "aggregate",
        "grid_aggregate",
        "distance_from",
        "country_tag",
        *_GEOMETRY_OPS,
    }
    result = list(records)
    for operation in operations:
        op = str(operation.get("op") or "")
        if op not in allowed:
            return result, "Only supported declarative evidence operations are allowed."
        field = str(operation.get("field") or "")
        if op in {"sort", "attribute_filter", "aggregate"}:
            operation["field"] = field = _stored_field(field, result)
        if op == "grid_aggregate":
            field = str(operation.get("value_field") or "")
        if op == "temporal_filter":
            field = str(operation.get("field") or "timestamp")
        if (
            op
            in {
                "sort",
                "attribute_filter",
                "aggregate",
                "grid_aggregate",
                "temporal_filter",
            }
            and field
            and result
            and not any(field in _properties(item) for item in result)
        ):
            # Ranking or filtering on an absent field would succeed silently
            # on the record order; the requested analysis is not applicable.
            available = sorted(
                {
                    key
                    for item in result
                    for key, value in _properties(item).items()
                    if not isinstance(value, (dict, list))
                }
            )[:24]
            return result, (
                f"No '{field}' field, so {op} cannot be applied. "
                f"Fields: {', '.join(available) or 'none'}. "
                "Use one of them, or say the variable is unavailable."
            )
        if op == "attribute_filter":
            field = str(operation.get("field") or "")
            operator = str(operation.get("operator") or "eq")
            expected = operation.get("value")
            if not field or operator not in {
                "eq",
                "neq",
                "in",
                "contains",
                "gt",
                "gte",
                "lt",
                "lte",
            }:
                return (
                    result,
                    "attribute_filter requires a field and supported operator.",
                )
            result = [
                item
                for item in result
                if _matches(_properties(item).get(field), operator, expected)
            ]
        elif op == "temporal_filter":
            field = str(operation.get("field") or "timestamp")
            try:
                start = _timestamp(operation.get("start"))
                end = _timestamp(operation.get("end"))
            except ValueError:
                return (
                    result,
                    "temporal_filter bounds must be ISO times or epoch values.",
                )
            if start is None and end is None:
                return result, "temporal_filter requires a start or end bound."
            if start is not None and end is not None and start > end:
                return result, "temporal_filter start is after its end."
            filtered: list[dict[str, Any]] = []
            for item in result:
                try:
                    value = _timestamp(_properties(item).get(field))
                except ValueError:
                    continue
                if (
                    value is not None
                    and (start is None or value >= start)
                    and (end is None or value <= end)
                ):
                    filtered.append(item)
            result = filtered
        elif op == "sort":
            field = str(operation.get("field") or "")
            if not field:
                return result, "sort requires a field."
            present = [
                item for item in result if _properties(item).get(field) is not None
            ]
            missing = [item for item in result if _properties(item).get(field) is None]
            present.sort(
                key=lambda item: _sort_key(_properties(item).get(field)),
                reverse=bool(operation.get("descending", True)),
            )
            result = present + missing
        elif op == "limit":
            count = operation.get("value")
            if (
                not isinstance(count, int)
                or isinstance(count, bool)
                or not 1 <= count <= 10000
            ):
                return result, "limit must be an integer between 1 and 10000."
            result = result[:count]
        elif op == "field_projection":
            fields = operation.get("fields")
            if not is_json_array(fields) or not fields:
                return result, "field_projection requires a non-empty fields list."
            operation["fields"] = stored = [
                _stored_field(str(key), result) for key in fields
            ]
            result = [_project(item, stored) for item in result]
        elif op == "aggregate":
            metric = str(operation.get("metric") or "sum")
            field = str(operation.get("field") or "")
            group_by = str(operation.get("group_by") or "")
            if not field or not group_by:
                return result, "aggregate requires field and group_by."
            groups: dict[str, list[float]] = {}
            for item in result:
                value = _numeric(_properties(item).get(field))
                group = str(_properties(item).get(group_by) or "")
                if value is not None or metric == "count":
                    groups.setdefault(group, []).append(value or 0.0)
            result = [
                {
                    group_by: group,
                    field: _aggregate(values, metric),
                    "count": len(values),
                }
                for group, values in groups.items()
            ]
        elif op == "grid_aggregate":
            result = _grid_aggregate(result, operation)
        elif op in _GEOMETRY_OPS:
            try:
                result = _geometry_operation(result, operation)
            except geometry_ops.GeometryOperationError as exc:
                return result, str(exc)
        elif op == "spatial_filter":
            result, error = _spatial_filter(result, operation)
            if error is not None:
                return result, error
        elif op == "distance_from":
            longitude, latitude = operation["center"]
            for item in result:
                point = _record_point(item)
                if point is not None:
                    _properties(item)["distance_km"] = round(
                        geodesic_distance_m(latitude, longitude, point[1], point[0])
                        / 1000.0,
                        3,
                    )
        elif op == "country_tag":
            for item in result:
                point = _record_point(item)
                if point is not None:
                    _properties(item)["country_iso2"] = country_at(point[0], point[1])
    return result, None


###############################################################################
def _stored_field(field: str, records: list[dict[str, Any]]) -> str:
    """Map a path shown in summaries to the flat key the records store it under."""

    leaf = field.rsplit(".", 1)[-1]
    if (
        leaf != field
        and not any(field in _properties(item) for item in records)
        and any(leaf in _properties(item) for item in records)
    ):
        return leaf
    return field


###############################################################################
def _project(item: dict[str, Any], fields: list[str]) -> dict[str, Any]:
    """Keep the requested attributes and the record's location."""

    properties = _properties(item)
    projected = {key: properties[key] for key in fields if key in properties}
    if properties is not item:
        return {
            **{key: item[key] for key in ("type", "geometry") if key in item},
            "properties": projected,
        }
    return {
        **{
            key: item[key]
            for key in ("geometry", "latitude", "longitude")
            if key in item
        },
        **projected,
    }


###############################################################################
def _matches(actual: Any, operator: str, expected: Any) -> bool:
    if operator == "eq":
        return actual == expected
    if operator == "neq":
        return actual != expected
    if operator == "in":
        return is_json_array(expected) and actual in expected
    if operator == "contains":
        if isinstance(actual, str) and isinstance(expected, str):
            return expected in actual
        return is_json_array(actual) and expected in actual
    if isinstance(actual, str) and isinstance(expected, str):
        # Event times are ISO text; compare them as instants.
        try:
            actual, expected = _timestamp(actual), _timestamp(expected)
        except ValueError:
            return False
    if not (
        isinstance(actual, (int, float))
        and isinstance(expected, (int, float))
        and not isinstance(actual, bool)
        and not isinstance(expected, bool)
    ):
        return False
    if operator == "gt":
        return actual > expected
    if operator == "gte":
        return actual >= expected
    if operator == "lt":
        return actual < expected
    return actual <= expected


###############################################################################
def _spatial_filter(
    records: list[dict[str, Any]], operation: dict[str, Any]
) -> tuple[list[dict[str, Any]], str | None]:
    field = str(operation.get("field") or "geometry")
    center = operation.get("center")
    radius_km = operation.get("radius_km")
    if (
        not is_json_array(center)
        or len(center) != 2
        or not isinstance(radius_km, (int, float))
        or isinstance(radius_km, bool)
        or radius_km <= 0
    ):
        return records, "spatial_filter requires center and positive radius_km."
    try:
        lon0, lat0 = float(center[0]), float(center[1])
        radius_value = float(radius_km)
    except TypeError, ValueError:
        return records, "spatial_filter requires numeric center and radius."
    if not -180 <= lon0 <= 180 or not -90 <= lat0 <= 90:
        return records, "spatial_filter center is outside coordinate bounds."

    def within(item: dict[str, Any]) -> bool:
        point = _record_point(item, field=field)
        if point is None:
            return False
        lon, lat = point
        dlat = math.radians(lat - lat0)
        dlon = math.radians(lon - lon0)
        a = (
            math.sin(dlat / 2) ** 2
            + math.cos(math.radians(lat0))
            * math.cos(math.radians(lat))
            * math.sin(dlon / 2) ** 2
        )
        distance = 6371.0 * 2 * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1 - a)))
        return distance <= radius_value

    return [item for item in records if within(item)], None


###############################################################################
def _failure(
    *, tool_name: str, code: str, message: str, recovery: str, started: float
) -> ToolResult:
    return ToolResult(
        call_id="handler-call",
        tool_name=tool_name,
        status="failed",
        summary=message,
        error=ToolExecutionError(
            error_type=(
                "state_conflict"
                if code in {"unknown_evidence", "failed_evidence"}
                else "semantic_validation"
            ),
            code=code,
            message=message,
            retryable=False,
            recovery=recovery,  # type: ignore[arg-type]
        ),
        metadata=ToolExecutionMetadata(
            duration_ms=max(0, int((time.perf_counter() - started) * 1000))
        ),
    )


###############################################################################
def _properties(item: dict[str, Any]) -> dict[str, Any]:
    properties = item.get("properties")
    return properties if is_json_object(properties) else item


###############################################################################
def _numeric(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except TypeError, ValueError:
        return None


###############################################################################
def _sort_key(value: Any) -> tuple[int, Any]:
    number = _numeric(value)
    return (0, number) if number is not None else (1, str(value))


###############################################################################
def _timestamp(value: Any) -> float | None:
    if value is None or value == "":
        return None
    number = _numeric(value)
    if number is not None:
        return number / 1000 if abs(number) >= 100_000_000_000 else number
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).timestamp()


###############################################################################
def _record_point(
    item: dict[str, Any], *, field: str = "geometry"
) -> tuple[float, float] | None:
    geometry = item.get(field)
    coordinates = (
        geometry.get("coordinates")
        if is_json_object(geometry) and geometry.get("type") == "Point"
        else geometry
        if is_json_array(geometry)
        else None
    )
    props = _properties(item)
    if not is_json_array(coordinates) or len(coordinates) < 2:
        coordinates = [props.get("longitude"), props.get("latitude")]
    lon, lat = _numeric(coordinates[0]), _numeric(coordinates[1])
    if lon is None or lat is None or not (-180 <= lon <= 180 and -90 <= lat <= 90):
        return None
    return lon, lat


###############################################################################
def _preview(item: dict[str, Any]) -> dict[str, Any]:
    """A preview record without polygon or line coordinates."""

    geometry = item.get("geometry")
    if is_json_object(geometry) and geometry.get("type") != "Point":
        return {key: value for key, value in item.items() if key != "geometry"}
    return item


###############################################################################
def _compact_record(item: dict[str, Any]) -> dict[str, Any]:
    return {
        key: value
        for key, value in _properties(item).items()
        if not isinstance(value, (list, dict))
    }


###############################################################################
def _aggregate(values: list[float], metric: str) -> float:
    if metric == "count":
        return float(len(values))
    if metric == "mean":
        return sum(values) / len(values)
    if metric == "max":
        return max(values)
    if metric == "min":
        return min(values)
    return sum(values)


###############################################################################
def _grid_aggregate(
    records: list[dict[str, Any]], operation: dict[str, Any]
) -> list[dict[str, Any]]:
    size = float(operation["cell_size_deg"])
    field = operation.get("value_field")
    groups: dict[tuple[int, int], list[dict[str, Any]]] = {}
    for item in records:
        point = _record_point(item)
        if point is not None:
            key = (
                math.floor((point[0] + 180) / size),
                math.floor((point[1] + 90) / size),
            )
            groups.setdefault(key, []).append(item)
    cells: list[dict[str, Any]] = []
    for (x, y), items in groups.items():
        west, south = x * size - 180, y * size - 90
        east, north = min(180.0, west + size), min(90.0, south + size)
        valued = (
            [
                (value, item)
                for item in items
                if (value := _numeric(_properties(item).get(field))) is not None
            ]
            if field
            else []
        )
        values = [value for value, _item in valued]
        # The representative is the record with the largest value; negative
        # values (sub-zero temperatures) must not lose to missing ones.
        representative = (
            max(valued, key=lambda pair: pair[0])[1] if valued else items[0]
        )
        cells.append(
            {
                "longitude": (west + east) / 2,
                "latitude": (south + north) / 2,
                "cell_bbox": [west, south, east, north],
                "count": len(items),
                "sum": sum(values),
                "mean": sum(values) / len(values) if values else None,
                "max": max(values) if values else None,
                "representative": _compact_record(representative),
            }
        )
    order_by = str(operation.get("order_by") or "count")
    # Cells without the ordering value sort last instead of as zero.
    return sorted(
        cells,
        key=lambda item: (item.get(order_by) is not None, item.get(order_by) or 0),
        reverse=True,
    )


###############################################################################
def _shared_units(parents: list[dict[str, Any]]) -> dict[str, str]:
    """Units every parent agrees on; a conflicting unit stays unknown."""

    tables = [json_object(parent.get("units")) for parent in parents]
    if not tables:
        # A geometry derived only from resolved places has no parent units.
        return {}
    return {
        key: unit
        for key, unit in tables[0].items()
        if isinstance(unit, str) and all(table.get(key) == unit for table in tables)
    }


###############################################################################
def _inherited_assessment(
    parents: list[dict[str, Any]],
) -> tuple[str | None, dict[str, Any]]:
    """Carry the parents' source and scope facts onto derived evidence.

    A ranking of earlier evidence is exactly as relevant and as well scoped as
    the evidence it was derived from, so later turns can complete from it
    without fetching the same data again.  A missing parent fact stays unknown.
    """

    capability_ids = {
        str(parent.get("capability_id"))
        for parent in parents
        if parent.get("capability_id")
    }
    coverages = [json_object(parent.get("coverage")) for parent in parents]
    sources = {
        str(json_object(parent.get("query")).get("location_ref") or "")
        for parent in parents
    } | {
        str(ref)
        for item in coverages
        for ref in json_array(item.get("source_location_refs"))
    }
    coverage: dict[str, Any] = {
        "derived": True,
        "source_location_refs": sorted(source for source in sources if source),
    }
    for flag in ("spatial_scope_satisfied", "temporal_scope_satisfied"):
        values: list[object] = [item.get(flag) for item in coverages]
        if values and all(value is True for value in values):
            coverage[flag] = True
        elif any(value is False for value in values):
            coverage[flag] = False
    return (next(iter(capability_ids)) if len(capability_ids) == 1 else None), coverage


__all__ = ["EvidenceToolHandler"]

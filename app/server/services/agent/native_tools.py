"""Typed native tool registrations used by the composed runtime."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import json
import math
from collections.abc import Callable, Mapping
from functools import partial
from itertools import chain
from typing import Any, cast

from pydantic import BaseModel, TypeAdapter

from server.common.typing import is_json_array, json_array, json_object
from server.configurations.settings import MapSettings
from server.domain.agent.capability_domains import CapabilityDomain
from server.domain.agent.capability_route import AgentPhase, AgentRunState
from server.domain.agent.map_plan import (
    AddEvidenceLayerAction,
    KeepOnlyLayersAction,
    MapAction,
    MapPlan,
    MarkLocationsAction,
    RemoveLayerAction,
    is_mark_locations_operation,
)
from server.domain.agent.tool_result import (
    ToolExecutionError,
    ToolExecutionMetadata,
    ToolResult,
)
from server.domain.agent.tools import RegisteredTool
from server.domain.llm.types import LLMToolDefinition
from server.repositories.agent_evidence import AgentEvidenceRepository
from server.repositories.chat_history import ChatHistoryRepository
from server.services.agent.basemap_intent import basemap_descriptions
from server.services.agent.capability_execution import (
    CapabilityExecutionService,
    ToolExecutionContext,
)
from server.services.agent.completion import (
    analysis_unsupported,
    follow_up_location_keys,
    geometry_result,
    key_names_variable,
    requirement_for_location,
    uncovered_map_targets,
    uncovered_route_targets,
    lost_route_targets,
)
from server.services.agent.map_plan_service import MapPlanService
from server.services.agent.tool_definitions import (
    ApplyMapPlanInput,
    CapabilityDiscoveryInput,
    DescribeCapabilityInput,
    ExecuteCapabilityInput,
    ExecuteCapabilityToolInput,
    InspectEvidenceInput,
    MeasureGeospatialInput,
    ProviderLayerDiscoveryInput,
    ResolveLocationInput,
    RouteRequestInput,
    TransformEvidenceInput,
    SearchConversationHistoryInput,
)
from server.services.agent.tool_handlers.catalog import CatalogToolHandler
from server.services.agent.tool_handlers.evidence import (
    EvidenceToolHandler,
    PlaceLabeler,
)
from server.services.agent.tool_handlers.location import (
    CURRENT_VIEW_SOURCE,
    LocationToolHandler,
)
from server.services.agent.tool_handlers.measure import MeasureToolHandler
from server.services.agent.tool_handlers.provider_layers import ProviderLayerToolHandler
from server.services.agent.tool_handlers.history import HistoryToolHandler
from server.services.agent.tool_registry import ToolRegistry
from server.services.geospatial.capability_registry import (
    CapabilityArgumentSchemaError,
    CapabilityRegistry,
    normalized_execution_contract,
)
from server.services.agent.stated_thresholds import stated_thresholds
from server.services.geospatial.provider_registry import ProviderRegistry
from server.services.geospatial.runtime_registry import RuntimeRegistry
from server.services.agent.location_resolver import LocationResolver
from server.domain.agent.decision import ResolvedLocation
from server.domain.agent.presentation_contract import FINE_LOCATION_TYPES
from server.common.identifiers import location_ref_matches, normalize_target_key
from server.contracts.geospatial import ExecutionExtent


_MODEL_PHASE = frozenset({AgentPhase.BUILD_TOOL_CONTEXT})
_ROUTE_PHASE = frozenset({AgentPhase.ROUTE_REQUEST})
_ANY_DOMAIN: frozenset[CapabilityDomain] = frozenset()
_DATA = frozenset({CapabilityDomain.DATA_RETRIEVAL, CapabilityDomain.SPATIAL_ANALYSIS})
_MAP = frozenset({CapabilityDomain.MAP_RENDERING, CapabilityDomain.MAP_STATE})

# A longer shortlist is cheaper to describe on demand than to spell out.
MAX_INLINE_SOURCES = 12

type JsonValue = (
    None | bool | int | float | str | list["JsonValue"] | dict[str, "JsonValue"]
)
type JsonSchema = dict[str, JsonValue]


###############################################################################
def _validated_basemap_ids(capability_registry: CapabilityRegistry) -> list[str]:
    """Return the exact canonical basemap IDs exposed by the active catalog."""

    return sorted(
        {
            str(item.get("id") or "").strip()
            for item in capability_registry.list_basemaps()
            if str(item.get("id") or "").strip()
        }
    )


###############################################################################
def _map_plan_schema(
    input_model: type[BaseModel],
    basemap_ids: list[str],
    basemap_descriptions: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Specialize the public map schema with the active canonical basemaps."""

    schema: JsonSchema = input_model.model_json_schema()

    def specialize(value: JsonValue) -> None:
        if isinstance(value, dict):
            properties = value.get("properties")
            if isinstance(properties, dict):
                action = properties.get("action")
                capability_id = properties.get("capability_id")
                if (
                    isinstance(action, dict)
                    and action.get("const") == "set_basemap"
                    and isinstance(capability_id, dict)
                ):
                    capability_id["enum"] = list(basemap_ids)
                    if basemap_descriptions:
                        capability_id["description"] = "Basemap IDs: " + "; ".join(
                            f"{basemap_id} = {basemap_descriptions[basemap_id]}"
                            for basemap_id in basemap_ids
                            if basemap_id in basemap_descriptions
                        )
            for child in value.values():
                specialize(child)
        elif isinstance(value, list):
            for child in value:
                specialize(child)

    specialize(schema)
    return schema


###############################################################################
def _inline_schema_refs(schema: JsonSchema) -> JsonSchema:
    """Resolve local ``$defs`` references so weaker models see enums inline.

    Generated ``title`` strings only repeat the property name, so they are
    dropped to keep the inlined tool schemas small.
    """

    raw_definitions = schema.get("$defs")
    definitions = raw_definitions if isinstance(raw_definitions, dict) else {}

    def resolve(value: JsonValue, active: frozenset[str]) -> JsonValue:
        if isinstance(value, list):
            return [resolve(item, active) for item in value]
        if not isinstance(value, dict):
            return value
        ref = value.get("$ref")
        if isinstance(ref, str) and ref.startswith("#/$defs/"):
            name = ref.removeprefix("#/$defs/")
            target = definitions.get(name)
            if name in active or not isinstance(target, dict):
                raise ValueError(f"Cannot inline schema reference '{ref}'.")
            siblings = {key: item for key, item in value.items() if key != "$ref"}
            return resolve({**target, **siblings}, active | {name})
        return {
            key: resolve(item, active)
            for key, item in value.items()
            if key != "$defs" and not (key == "title" and isinstance(item, str))
        }

    try:
        resolved = resolve(schema, frozenset())
    except ValueError:
        return schema
    return resolved if isinstance(resolved, dict) else schema


###############################################################################
def register_agent_tools(
    registry: ToolRegistry,
    *,
    capability_registry: CapabilityRegistry,
    runtime_registry: RuntimeRegistry,
    provider_registry: ProviderRegistry,
    evidence_repository: AgentEvidenceRepository,
    location_resolver: LocationResolver,
    geospatial_api_service: Any,
    history_repository: ChatHistoryRepository | None = None,
    place_labeler: PlaceLabeler | None = None,
    default_basemap_id: Callable[[], str] = lambda: MapSettings().default_basemap_id,
) -> None:
    """Register the permanent model-facing native tool surface once."""

    capability_execution = CapabilityExecutionService(
        capability_registry=capability_registry,
        runtime_registry=runtime_registry,
        provider_registry=provider_registry,
        evidence_repository=evidence_repository,
    )
    map_plan = MapPlanService(
        capability_registry=capability_registry,
        evidence_repository=evidence_repository,
        default_basemap_id=default_basemap_id,
    )
    catalog = CatalogToolHandler(
        capability_registry=capability_registry,
        runtime_registry=runtime_registry,
    )
    evidence = EvidenceToolHandler(
        repository=evidence_repository,
        place_labeler=place_labeler,
        raster_sampler=getattr(geospatial_api_service, "sample_capability", None),
    )
    location = LocationToolHandler(resolver=location_resolver)
    provider_layers = ProviderLayerToolHandler(
        geospatial_api_service=geospatial_api_service,
        evidence_repository=evidence_repository,
    )
    history = (
        HistoryToolHandler(repository=history_repository)
        if history_repository is not None
        else None
    )
    basemap_ids = _validated_basemap_ids(capability_registry)
    discovery_schema = ProviderLayerDiscoveryInput.model_json_schema()
    discovery_ids = getattr(provider_registry, "layer_discovery_ids", ())
    if discovery_ids:
        discovery_schema["properties"]["provider_id"]["enum"] = list(discovery_ids)

    registrations = (
        _registration(
            name="route_request",
            description="Select one bounded high-level AEGIS capability route.",
            input_model=RouteRequestInput,
            parameters_json_schema=_inline_schema_refs(
                RouteRequestInput.model_json_schema()
            ),
            handler=_route_handler,
            domains=_ANY_DOMAIN,
            phases=_ROUTE_PHASE,
            visibility="internal",
            prerequisites=frozenset(),
            idempotent=True,
        ),
        _registration(
            name="resolve_geospatial_location",
            description=(
                "Resolve a user-requested geographic target. Use this before "
                "capability discovery or execution whenever the route requires "
                "a location; it returns the server-owned concrete point/bbox."
            ),
            input_model=ResolveLocationInput,
            handler=location.resolve,
            domains=frozenset({CapabilityDomain.PLACE_SEARCH}),
            phases=_MODEL_PHASE,
            visibility="model",
            prerequisites=frozenset({"route", "location_required", "location_missing"}),
            idempotent=False,
        ),
        _registration(
            name="discover_geospatial_capabilities",
            description=(
                "Discover eligible geospatial capabilities from the validated "
                "route and catalog. For an inventory request, follow "
                "each next_cursor until it is null before presenting the list "
                "as complete."
            ),
            input_model=CapabilityDiscoveryInput,
            handler=catalog.discover,
            domains=_ANY_DOMAIN,
            phases=_MODEL_PHASE,
            visibility="model",
            prerequisites=frozenset(
                {"route", "capability_shortlist_missing", "location_if_required"}
            ),
            idempotent=True,
        ),
        _registration(
            name="discover_geospatial_provider_layers",
            description=(
                "Discover bounded provider-native layer metadata for an explicitly "
                "routed provider when the manifest catalog is insufficient."
            ),
            input_model=ProviderLayerDiscoveryInput,
            parameters_json_schema=discovery_schema,
            handler=provider_layers.discover,
            domains=frozenset({CapabilityDomain.PROVIDER_DISCOVERY}),
            phases=_MODEL_PHASE,
            visibility="model",
            prerequisites=frozenset({"route", "provider_discovery_route"}),
            idempotent=True,
            semantic_validator=_provider_layer_semantic_validator,
        ),
        _registration(
            name="describe_geospatial_capability",
            description=(
                "Describe one shortlisted capability, including its execution "
                "contract and bounded argument schema."
            ),
            input_model=DescribeCapabilityInput,
            handler=catalog.describe,
            domains=_ANY_DOMAIN,
            phases=_MODEL_PHASE,
            visibility="model",
            prerequisites=frozenset(
                {"route", "capability_shortlist", "location_if_required"}
            ),
            idempotent=True,
            semantic_validator=_describe_semantic_validator,
        ),
        _registration(
            name="execute_geospatial_capability",
            description=(
                "Execute one shortlisted geospatial capability using the resolved "
                "server-owned extent. Use only after location and shortlist "
                "prerequisites are satisfied; success or valid_empty satisfies "
                "the matching provider-data obligation."
            ),
            input_model=ExecuteCapabilityToolInput,
            handler=_execute_capability_handler(capability_execution),
            domains=_ANY_DOMAIN,
            phases=_MODEL_PHASE,
            visibility="model",
            prerequisites=frozenset(
                {
                    "route",
                    "capability_shortlist",
                    "location_if_required",
                    "data_route",
                    "data_obligation_unmet",
                }
            ),
            idempotent=False,
            semantic_validator=partial(
                _capability_semantic_validator,
                capability_registry=capability_registry,
            ),
            argument_schema_provider=_execute_argument_schema_provider(
                capability_registry
            ),
            parameters_provider=partial(_source_parameters, capability_registry),
        ),
        _registration(
            name="inspect_evidence",
            description=(
                "Inspect bounded metadata, statistics (min, max and the "
                "record at each extreme) or record pages from stored "
                "evidence. Set sort_by on a page to read the top records by "
                "one field without creating derived evidence. values_at "
                "reads raster imagery values at points."
            ),
            input_model=InspectEvidenceInput,
            parameters_json_schema=_inline_schema_refs(
                InspectEvidenceInput.model_json_schema()
            ),
            handler=evidence.inspect,
            domains=_DATA,
            phases=_MODEL_PHASE,
            visibility="model",
            prerequisites=frozenset(
                {"route", "evidence", "evidence_analysis_required"}
            ),
            idempotent=True,
        ),
        _registration(
            name="transform_evidence",
            description=(
                "Run operations in order on stored evidence: attribute_filter "
                "(eq, neq, in, contains, gt, gte, lt, lte), temporal_filter, "
                "spatial_filter, sort (largest first), limit, field_projection, "
                "aggregate, grid_aggregate, distance_from, country_tag, area, "
                "buffer, spatial_join, overlay. ref scopes area/buffer to one "
                "input; buffer location_ref buffers a resolved place, an input "
                "named by its target_id."
            ),
            input_model=TransformEvidenceInput,
            parameters_json_schema=_inline_schema_refs(
                TransformEvidenceInput.model_json_schema()
            ),
            handler=evidence.transform,
            domains=_DATA,
            phases=_MODEL_PHASE,
            visibility="model",
            prerequisites=frozenset(
                {"route", "evidence", "evidence_analysis_required"}
            ),
            # A pure function of stored evidence: repeating it adds nothing.
            idempotent=True,
            semantic_validator=_evidence_semantic_validator,
        ),
        _registration(
            name="measure_geospatial",
            description=(
                "Measure resolved locations deterministically: geodesic "
                "distance and bearing between them, their extent and area, or "
                "the country containing each. Use it instead of estimating."
            ),
            input_model=MeasureGeospatialInput,
            handler=MeasureToolHandler().measure,
            domains=_ANY_DOMAIN,
            phases=_MODEL_PHASE,
            visibility="model",
            prerequisites=frozenset({"route", "location", "measurement_relevant"}),
            idempotent=True,
        ),
        _registration(
            name="apply_map_plan",
            description=(
                "Prepare a typed map candidate from resolved location and valid "
                "evidence. Use only the enumerated canonical basemap IDs and "
                "exact evidence references from successful tool results."
            ),
            input_model=ApplyMapPlanInput,
            parameters_json_schema=_inline_schema_refs(
                _map_plan_schema(
                    ApplyMapPlanInput,
                    basemap_ids,
                    basemap_descriptions(capability_registry.list_basemaps()),
                )
            ),
            handler=_apply_map_plan_handler(map_plan),
            domains=_MAP,
            phases=_MODEL_PHASE,
            visibility="model",
            # A location-only map is a valid candidate: it can contain a
            # validated basemap and viewport without fabricating a data layer.
            prerequisites=frozenset(
                {
                    "route",
                    "location",
                    "map_presentation",
                    "analysis_complete_if_required",
                }
            ),
            idempotent=False,
            semantic_validator=_map_plan_semantic_validator,
        ),
    )
    if history is not None:
        registrations += (
            _registration(
                name="search_conversation_history",
                description=(
                    "Search bounded original user and assistant messages in the "
                    "active conversation. Results are paged and never cross "
                    "conversation boundaries."
                ),
                input_model=SearchConversationHistoryInput,
                handler=history.search_conversation_history,
                domains=_ANY_DOMAIN,
                phases=_MODEL_PHASE,
                visibility="model",
                prerequisites=frozenset({"route", "history_recall_required"}),
                idempotent=True,
            ),
        )
    for tool in registrations:
        registry.register(tool)


###############################################################################
def _registration(
    *,
    name: str,
    description: str,
    input_model: type[BaseModel],
    handler: Any,
    domains: frozenset[CapabilityDomain],
    phases: frozenset[AgentPhase],
    visibility: str,
    prerequisites: frozenset[str],
    idempotent: bool,
    semantic_validator: Any = None,
    argument_schema_provider: Any = None,
    parameters_provider: Any = None,
    parameters_json_schema: dict[str, Any] | None = None,
) -> RegisteredTool:
    return RegisteredTool(
        definition=LLMToolDefinition(
            name=name,
            description=description,
            parameters_json_schema=parameters_json_schema
            or input_model.model_json_schema(),
        ),
        input_model=input_model,
        handler=handler,
        domains=domains,
        phases=phases,
        visibility=visibility,  # type: ignore[arg-type]
        prerequisites=prerequisites,
        timeout_key="tool_execution_seconds",
        idempotent=idempotent,
        result_normalizer=_normalize_result,
        semantic_validator=semantic_validator,
        argument_schema_provider=argument_schema_provider,
        parameters_provider=parameters_provider,
    )


###############################################################################
def _execute_capability_handler(service: CapabilityExecutionService) -> Any:
    async def execute(
        request: ExecuteCapabilityToolInput, state: AgentRunState
    ) -> ToolResult:
        internal_request = ExecuteCapabilityInput.model_validate(
            request.model_dump(mode="python")
        )
        contract = service.capability_registry.execution_contract(
            internal_request.capability_id
        )
        scope_kinds = json_array(contract.get("supported_scope_kinds"))
        bound_request = _bind_execute_request(
            internal_request,
            state,
            # An unknown contract keeps the point; only a declared one narrows it.
            point_scope=not scope_kinds or "point" in scope_kinds,
        )
        stated = stated_thresholds(
            state.user_message, json_array(contract.get("threshold_filters"))
        )
        if stated:
            # The user's own bound wins over a dropped or rewritten model value.
            bound_request = bound_request.model_copy(
                update={"filters": {**bound_request.filters, **stated}}
            )
        if ordering := _rank_ordering(state, contract):
            bound_request = bound_request.model_copy(
                update={"arguments": {**bound_request.arguments, "order_by": ordering}}
            )
        location = _location_for_request(bound_request, state)
        context = ToolExecutionContext(
            conversation_id=state.conversation_id,
            run_id=state.run_id,
        )
        # An identical request a compatible earlier turn already answered is
        # served from its stored evidence, without a provider call.
        reused = (
            await service.reuse_evidence(
                bound_request, context, state.prior_tasks, now=datetime.now(UTC)
            )
            if state.prior_tasks
            else None
        )
        result = reused or await service.execute_capability(
            bound_request,
            context,
            location=location,
            date_fallback_text=state.user_message,
        )
        if state.route is not None and result.status != "failed":
            result.metadata.covered_queries = (
                service.capability_registry.covered_queries(
                    bound_request.capability_id, state.route.capability_queries
                )
            )
        return result

    return execute


POINT_PLACE_TYPES = FINE_LOCATION_TYPES | frozenset(
    {"city", "town", "village", "municipality", "hamlet"}
)


# Distance searched around a place when the request states none.
SURROUNDINGS_RADIUS_M = 5_000.0


###############################################################################
def _rank_ordering(state: AgentRunState, contract: Mapping[str, Any]) -> str | None:
    """The ordering a capped query needs so a top-k ranking sees every record."""

    analysis = state.route.analysis if state.route is not None else None
    if analysis is None or analysis.kind != "rank" or analysis.order != "descending":
        return None
    return next(
        (
            ordering
            for ordering in json_array(contract.get("rank_orderings"))
            if isinstance(ordering, str)
            and key_names_variable(ordering, analysis.metric)
        ),
        None,
    )


###############################################################################
def _bind_execute_request(
    request: ExecuteCapabilityInput,
    state: AgentRunState,
    *,
    point_scope: bool = True,
) -> ExecuteCapabilityInput:
    """Bind model intent to server-owned route, scope, and location values.

    The model may select a capability and provide user-semantic filters, but
    it must not be able to move an execution to a different resolved target or
    smuggle provider geometry/time arguments through the generic arguments
    object. The route compiler is the source of truth once it exists.
    """

    goal = state.goal
    if goal is None:
        return request

    updates: dict[str, Any] = {
        "operation": goal.operation or request.operation,
        # Execute requests are evidence-producing operations.  Provider
        # adapters may expose a descriptor-only mode for catalog/UI calls,
        # but the native agent must obtain the bounded payload needed for
        # completion, inspection, and map rendering.
        "arguments": {**_user_arguments(request.arguments), "live": True},
        # Task-owned route filters win; the model may only add new keys.
        "filters": {**request.filters, **goal.filters},
        "bbox": None,
    }
    # A derived follow-up point is queried as that point, not as the area.
    follow_up = _is_follow_up_location(str(request.location_ref or ""), state)
    if (
        goal.location_mode == "search_area"
        and not follow_up
        and not _is_point_place(_location_for_request(request, state))
    ):
        updates["arguments"]["sampling"] = "area"
    temporal = goal.temporal_scope
    requirement = requirement_for_location(state, str(request.location_ref or ""))
    if requirement is not None and requirement.temporal_scope is not None:
        # A compound request binds each target to its own window.
        temporal = requirement.temporal_scope.model_dump(mode="json")
    if temporal:
        temporal_mode = _optional_string(temporal.get("mode"))
        if temporal_mode and temporal_mode != "none":
            updates["temporal_mode"] = temporal_mode
        updates["start_time_iso"] = _optional_string(temporal.get("start_time_iso"))
        updates["end_time_iso"] = _optional_string(temporal.get("end_time_iso"))
        days = {"day": 1, "week": 7, "month": 30}.get(str(temporal.get("granularity")))
        # "Today" means the current calendar day. A synthesized now-minus-24h
        # start makes weather sampling include yesterday instead of midnight.
        if temporal_mode == "current" and temporal.get("granularity") == "day":
            days = None
        if days and not any(
            temporal.get(key)
            for key in ("start_time_iso", "end_time_iso", "reference_time_iso")
        ):
            now = datetime.now(UTC)
            if temporal_mode == "forecast":
                # A forecast looks ahead; a now-minus-N start silently turned
                # "tomorrow" or "next 24 hours" into the past day.
                updates["start_time_iso"] = now.isoformat()
                updates["end_time_iso"] = (now + timedelta(days=days)).isoformat()
            else:
                updates["start_time_iso"] = (now - timedelta(days=days)).isoformat()
        reference_time = _optional_string(temporal.get("reference_time_iso"))
        if reference_time:
            updates["arguments"] = {
                **updates["arguments"],
                "reference_time_iso": reference_time,
            }

    if not request.location_ref and len(goal.target_ids) == 1:
        updates["location_ref"] = goal.target_ids[0]

    bound = request.model_copy(update=updates)
    location = _location_for_request(bound, state)
    spatial = goal.spatial_scope[0] if goal.spatial_scope and not follow_up else {}
    if (
        requirement is not None
        and requirement.spatial_scope is not None
        and not follow_up
    ):
        spatial = requirement.spatial_scope.model_dump(mode="json")
    distance_m = _positive_float(spatial.get("distance_m")) or _argument_radius_m(
        request.arguments
    )
    if distance_m is not None:
        bound = bound.model_copy(update={"radius_m": distance_m})
    extent = _lower_execution_extent(
        spatial,
        location,
        radius_m=distance_m or bound.radius_m,
        point_scope=point_scope,
    )
    if extent is not None and extent.bbox is not None:
        bound = bound.model_copy(update={"bbox": list(extent.bbox)})
    return bound


###############################################################################
def _user_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    """Keep semantic provider arguments while removing invariant aliases."""

    owned = {
        "sampling",
        "bbox",
        "end",
        "end_time",
        "end_time_iso",
        "latitude",
        "location_ref",
        "location_refs",
        "longitude",
        "radius",
        "radius_km",
        "radius_m",
        "start",
        "start_time",
        "start_time_iso",
        "temporal_mode",
        "temporal_scope",
        "time",
    }
    return {
        key: value
        for key, value in arguments.items()
        if str(key).strip().casefold() not in owned
    }


###############################################################################
def _argument_radius_m(arguments: Mapping[str, Any]) -> float | None:
    """A radius the model put among the provider arguments, in metres."""

    radius_km = _positive_float(arguments.get("radius_km"))
    if radius_km is not None:
        return radius_km * 1000
    return _positive_float(arguments.get("radius_m"))


###############################################################################
def _optional_string(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


###############################################################################
def _positive_float(value: Any) -> float | None:
    try:
        number = float(value)
    except TypeError, ValueError:
        return None
    return number if math.isfinite(number) and number > 0 else None


###############################################################################
def _bbox_for_radius(location: ResolvedLocation, radius_m: float) -> list[float]:
    """Create a bounded approximate bbox from a resolved point and radius."""

    latitude_delta = radius_m / 111_320.0
    longitude_scale = max(0.01, math.cos(math.radians(location.latitude)))
    longitude_delta = radius_m / (111_320.0 * longitude_scale)
    return [
        max(-180.0, location.longitude - longitude_delta),
        max(-90.0, location.latitude - latitude_delta),
        min(180.0, location.longitude + longitude_delta),
        min(90.0, location.latitude + latitude_delta),
    ]


###############################################################################
def _surrounding_bbox(location: ResolvedLocation) -> list[float]:
    """The place's extent, widened when the place is too small to search in.

    "Near Tower Bridge" means the area around it: the bridge's own outline, a
    few hundred metres wide, holds almost no station, camera or gauge.
    """

    around = _bbox_for_radius(location, SURROUNDINGS_RADIUS_M)
    if not location.bbox:
        return around
    west, south, east, north = location.bbox
    if west > east or (
        east - west >= around[2] - around[0] and north - south >= around[3] - around[1]
    ):
        return list(location.bbox)
    return [
        min(west, around[0]),
        min(south, around[1]),
        max(east, around[2]),
        max(north, around[3]),
    ]


###############################################################################
def _lower_execution_extent(
    spatial: dict[str, Any],
    location: ResolvedLocation | None,
    *,
    radius_m: float | None,
    point_scope: bool = True,
) -> ExecutionExtent | None:
    """Lower semantic scope to one bounded provider-facing extent.

    ``point_scope`` is False for a source that cannot query a bare point (an
    event catalog would fall back to the whole world): a place with an extent
    is then queried as that area, and a bare point as its surroundings.
    """

    if location is None:
        return None
    semantic_kind = str(spatial.get("kind") or "").strip() or None
    target_ref = _optional_string(spatial.get("target_ref"))
    if radius_m is not None:
        bbox = _bbox_for_radius(location, radius_m)
        return ExecutionExtent(
            kind="radius",
            latitude=location.latitude,
            longitude=location.longitude,
            bbox=bbox,
            radius_m=radius_m,
            provenance_scope_kind=semantic_kind,
            target_ref=target_ref,
        )
    if location.bbox and semantic_kind == "radius":
        # "Around <place>" is a bounded user-semantic request even when the
        # route does not include an explicit distance.  Use the resolver's
        # place extent rather than allowing a provider to fall back to an
        # unbounded national collection query.
        return ExecutionExtent(
            kind="bbox",
            latitude=location.latitude,
            longitude=location.longitude,
            bbox=_surrounding_bbox(location),
            provenance_scope_kind=semantic_kind,
            target_ref=target_ref,
        )
    if location.bbox and (
        semantic_kind
        in {"administrative_geometry", "feature_geometry", "bbox", "viewport"}
        # The visible map is an area by definition, whatever scope was routed.
        or location.source == CURRENT_VIEW_SOURCE
        # A country or region target without a routed scope is still an area;
        # a bare point would let feeds fall back to a worldwide query.
        or (
            semantic_kind is None
            and str(location.location_type or "").casefold()
            in {"country", "region", "state", "province", "administrative", "continent"}
        )
        or (not point_scope and semantic_kind in {None, "point"})
    ):
        return ExecutionExtent(
            kind="bbox" if semantic_kind not in {"viewport"} else "viewport",
            latitude=location.latitude,
            longitude=location.longitude,
            bbox=(
                _surrounding_bbox(location)
                if not point_scope and semantic_kind in {None, "point"}
                else list(location.bbox)
            ),
            provenance_scope_kind=semantic_kind,
            target_ref=target_ref,
        )
    if not point_scope:
        return ExecutionExtent(
            kind="bbox",
            latitude=location.latitude,
            longitude=location.longitude,
            bbox=_surrounding_bbox(location),
            provenance_scope_kind=semantic_kind,
            target_ref=target_ref,
        )
    return ExecutionExtent(
        kind="point",
        latitude=location.latitude,
        longitude=location.longitude,
        provenance_scope_kind=semantic_kind,
        target_ref=target_ref,
    )


###############################################################################
def _names_goal_target(
    requested: str, state: AgentRunState, goal_targets: list[str]
) -> bool:
    """Accept a goal target named directly or through its resolved location.

    A follow-up goal may spell a place by its resolved label while the model
    passes that location's reference key, or the other way round. References
    are matched as written: a normalized key loses the minus sign of "0, -140".
    """

    if any(
        location_ref_matches(requested, goal, goal) for goal in goal_targets
    ) or _is_follow_up_location(requested, state):
        return True
    return any(
        location_ref_matches(requested, str(key), location.label)
        and any(
            location_ref_matches(goal, str(key), location.label)
            for goal in goal_targets
        )
        for key, location in state.location_refs.items()
    )


###############################################################################
def _is_point_place(location: ResolvedLocation | None) -> bool:
    """Whether a resolved target is a single place, queried as one point.

    A per-place value request ("compare Lugano and Milan") is a point query by
    contract even when the route also carries an analysis; only region-scale
    targets are sampled as an area.
    """

    return location is not None and location.location_type in POINT_PLACE_TYPES


###############################################################################
def _is_follow_up_location(requested: str, state: AgentRunState) -> bool:
    """Whether a reference names a point the run derived inside its area."""

    if not requested:
        return False
    return any(
        location_ref_matches(requested, key, state.location_refs[key].label)
        for key in follow_up_location_keys(state)
    )


###############################################################################
def _location_for_request(
    request: ExecuteCapabilityInput, state: AgentRunState
) -> ResolvedLocation | None:
    requested = str(request.location_ref or "")
    goal_targets = [
        str(item)
        for item in (state.goal.target_ids if state.goal is not None else [])
        if normalize_target_key(str(item))
    ]
    if goal_targets and not _names_goal_target(requested, state, goal_targets):
        return None
    if normalize_target_key(requested):
        for key, location in state.location_refs.items():
            if location_ref_matches(requested, str(key), location.label):
                return location
        return None
    if len(state.location_refs) > 1:
        return None
    if state.location_refs:
        return next(iter(state.location_refs.values()))
    if state.active_map_session is not None:
        return state.active_map_session.resolved_location
    return None


###############################################################################
def _apply_map_plan_handler(service: MapPlanService) -> Any:
    async def apply(request: ApplyMapPlanInput, state: AgentRunState) -> ToolResult:
        # The run owns the only live map session, so the model cannot know the
        # collection revision better than the server: bind it here so a
        # speculative or stale value cannot reject a valid plan.
        request = _with_rejected_layers(request, state)
        active = state.active_map_session
        plan = MapPlan.model_validate(
            {
                **request.model_dump(mode="python"),
                "expected_collection_revision": (
                    active.overlay_collection.revision if active is not None else 0
                ),
            }
        )
        return await service.apply(
            plan,
            state,
            ToolExecutionContext(
                conversation_id=state.conversation_id,
                run_id=state.run_id,
            ),
        )

    return apply


###############################################################################
def _with_rejected_layers(
    request: ApplyMapPlanInput, state: AgentRunState
) -> ApplyMapPlanInput:
    """Keep the layer changes of a map the browser rejected.

    A rejected candidate is discarded, yet a correction often only names what
    changes ("fit the location"). The layers it added, removed or hid then come
    from that candidate.
    """

    if (
        state.prepared_map_session is not None
        or not state.render_observations
        or state.render_observations[-1].status != "failed"
    ):
        return request
    rejected = next(
        (
            result
            for result in reversed(state.tool_results)
            if result.tool_name == "apply_map_plan" and result.status == "success"
        ),
        None,
    )
    layers = json_array(json_object(rejected.data).get("layers")) if rejected else []
    replaces_layers = any(
        isinstance(item, AddEvidenceLayerAction) for item in request.actions
    )
    kept = [
        action
        for action in TypeAdapter(list[MapAction]).validate_python(layers)
        if action not in request.actions
        and not (replaces_layers and isinstance(action, AddEvidenceLayerAction))
    ]
    if not kept:
        return request
    return request.model_copy(update={"actions": [*kept, *request.actions]})


###############################################################################
def _plan_layer_refs(request: ApplyMapPlanInput, state: AgentRunState) -> set[str]:
    """Evidence refs visible after the plan: kept layers plus added ones."""

    removed = {
        action.instance_id
        for action in request.actions
        if isinstance(action, RemoveLayerAction)
    }
    kept_only = next(
        (
            set(action.instance_ids)
            for action in request.actions
            if isinstance(action, KeepOnlyLayersAction)
        ),
        None,
    )
    refs = {
        str(action.evidence_ref)
        for action in request.actions
        if isinstance(action, AddEvidenceLayerAction) and action.visible
    }
    if state.active_map_session is not None:
        for instance in state.active_map_session.overlay_collection.instances:
            if not instance.visible or instance.instance_id in removed:
                continue
            if kept_only is not None and instance.instance_id not in kept_only:
                continue
            refs.add(str(instance.descriptor.get("evidence_ref") or ""))
    return refs


###############################################################################
def _map_plan_semantic_validator(
    request: ApplyMapPlanInput, state: AgentRunState
) -> list[str]:
    """Admit only map actions backed by the current evidence boundary."""

    request = _with_rejected_layers(request, state)
    evidence_actions = [
        action
        for action in request.actions
        if isinstance(action, AddEvidenceLayerAction)
    ]
    known_evidence = {str(ref) for ref in state.evidence_refs if str(ref).strip()}
    errors: list[str] = []
    for action in evidence_actions:
        if action.evidence_ref not in known_evidence:
            errors.append(
                f"evidence_ref '{action.evidence_ref}' must exactly match a successful "
                "evidence-producing tool result in the current run."
            )
        if (
            state.route is not None
            and state.route.analysis is not None
            and not analysis_unsupported(state)
        ):
            derived_refs = {
                ref
                for result in state.tool_results
                if result.tool_name == "transform_evidence"
                and result.status == "success"
                for ref in result.evidence_refs
            }
            # A second source queried at a resolved result point (e.g. weather
            # at a ranked epicentre) is already located; it need not be ranked
            # by the first source's metric before it can share the map.
            follow_up_refs = {
                ref
                for result in state.tool_results
                if result.tool_name == "execute_geospatial_capability"
                and result.status in {"success", "partial"}
                and _is_follow_up_location(
                    str(
                        json_object(json_object(result.data).get("query")).get(
                            "location_ref"
                        )
                        or ""
                    ),
                    state,
                )
                for ref in result.evidence_refs
            }
            # Ranking names the top records; the user may still want them shown
            # among all the records they were ranked from.
            ranked_refs = {
                str(ref)
                for result in state.tool_results
                if state.route.analysis.kind == "rank"
                and result.tool_name == "transform_evidence"
                and result.status == "success"
                for ref in json_array(json_object(result.data).get("parent_refs"))
            }
            # Imagery cannot be ranked or filtered; it is context for a result
            # that the same map shows.
            raster_refs = {
                ref
                for result in state.tool_results
                if result.tool_name == "execute_geospatial_capability"
                and json_object(result.data).get("result_type") == "raster"
                for ref in result.evidence_refs
            }
            located_refs = derived_refs | follow_up_refs | ranked_refs
            # A stalled run that lost requested data derives nothing more: the
            # server maps the retrieved evidence and the answer discloses the
            # unmet analysis.
            settled = state.evidence_map_recovered and not derived_refs
            if (
                not settled
                and action.evidence_ref not in located_refs
                and not (
                    action.evidence_ref in raster_refs
                    and any(
                        item.evidence_ref in located_refs for item in evidence_actions
                    )
                )
            ):
                errors.append(
                    "Analysis maps must use located derived evidence or data queried at a resolved result point; for valid_empty use fit_location without an evidence layer."
                )

    if (
        state.route is not None
        and is_mark_locations_operation(state.route.operation)
        and not any(
            isinstance(action, MarkLocationsAction) for action in request.actions
        )
    ):
        errors.append(
            "The user asked to mark places on the map: include a mark_locations action "
            "with the location ref of every requested place. Framing the places with "
            "set_viewport does not mark them."
        )
    contract = state.completion_contract
    lost = lost_route_targets(state)
    pending = [item for item in uncovered_route_targets(state) if item not in lost]
    if contract is not None and contract.evidence_required and pending:
        errors.append(
            "Retrieve data with execute_geospatial_capability for every requested target "
            "before preparing the map. Targets still missing data: "
            + ", ".join(pending)
            + ". Earlier evidence for a target counts once it is confirmed for "
            "that target; otherwise execute the capability for it."
        )
    if contract is not None and contract.evidence_required and evidence_actions:
        missing = [
            item
            for item in uncovered_map_targets(state, _plan_layer_refs(request, state))
            if item not in lost
        ]
        if missing:
            errors.append(
                "The map must show a layer for every compared target. Missing: "
                + ", ".join(missing)
                + ". Add add_evidence_layer with that target's evidence_ref, or "
                "keep its existing layer."
            )
    if (
        contract is not None
        and contract.evidence_required
        and not evidence_actions
        and not _valid_empty_data_only(state)
    ):
        errors.append(
            "Data-bearing map plans must include add_evidence_layer with an exact "
            "evidence_ref from successful evidence-producing output; use a "
            "location-only map when the provider result is valid_empty."
        )
    return errors[:8]


###############################################################################
def _valid_empty_data_only(state: AgentRunState) -> bool:
    """Allow a location-only map when the provider found no matching data."""

    if state.route is not None and state.route.requires_geometry:
        result = geometry_result(state)
        return result is not None and result.status == "valid_empty"
    if state.route is not None and state.route.analysis is not None:
        transforms = [
            result
            for result in state.tool_results
            if result.tool_name == "transform_evidence"
        ]
        return bool(transforms) and transforms[-1].status == "valid_empty"
    data_results = [
        result
        for result in state.tool_results
        if result.tool_name in {"execute_geospatial_capability", "transform_evidence"}
    ]
    return bool(data_results) and all(
        result.status == "valid_empty" for result in data_results
    )


###############################################################################
async def _route_handler(
    _request: RouteRequestInput, _state: AgentRunState
) -> ToolResult:
    return ToolResult(
        call_id="handler-call",
        tool_name="route_request",
        status="failed",
        summary="Route selection is handled by the loop bootstrap.",
        error=ToolExecutionError(
            error_type="state_conflict",
            code="route_bootstrap_only",
            message="Route selection is handled by the loop bootstrap.",
            retryable=False,
            recovery="terminal",
        ),
        metadata=ToolExecutionMetadata(duration_ms=0),
    )


###############################################################################
def _normalize_result(value: Any, call_id: str) -> ToolResult:
    if not isinstance(value, ToolResult):
        raise TypeError("Native handlers must return ToolResult.")
    return value.model_copy(update={"call_id": call_id})


###############################################################################
def _capability_semantic_validator(
    request: ExecuteCapabilityInput,
    state: AgentRunState,
    *,
    capability_registry: CapabilityRegistry | None = None,
) -> list[str]:
    errors: list[str] = []
    if (
        state.route is not None
        and state.route.analysis is not None
        and any(
            result.tool_name == "execute_geospatial_capability"
            and result.metadata.capability_id == request.capability_id
            and result.status in {"success", "partial", "valid_empty"}
            # The same source for another place ("Milan and Turin") is new data.
            and normalize_target_key(
                str(
                    json_object(json_object(result.data).get("query")).get(
                        "location_ref"
                    )
                    or ""
                )
            )
            == normalize_target_key(request.location_ref or "")
            for result in state.tool_results
        )
    ):
        errors.append(
            "This capability already executed successfully for this place; choose a distinct capability or transform its evidence."
        )
    if state.capability_ids and request.capability_id not in state.capability_ids:
        errors.append(
            "capability_id is outside the validated route shortlist; use one of: "
            + ", ".join(state.capability_ids[:12])
            + "."
        )
    goal_targets = [
        str(item)
        for item in (state.goal.target_ids if state.goal is not None else [])
        if normalize_target_key(str(item))
    ]
    known_refs = (
        f" Use one of: {', '.join(list(state.location_refs)[:12])}."
        if state.location_refs
        else ""
    )
    requested_target = str(request.location_ref or "")
    if (
        normalize_target_key(requested_target)
        and goal_targets
        and not _names_goal_target(requested_target, state, goal_targets)
    ):
        errors.append(
            "location_ref must match an exact target in the validated goal; "
            f"another geography will not be substituted.{known_refs}"
        )
    elif request.location_ref:
        if _location_for_request(request, state) is None:
            errors.append(
                "location_ref must match one exact resolved location reference; "
                f"another location will not be substituted.{known_refs}"
            )
    elif len(state.location_refs) > 1:
        errors.append(
            f"location_ref is required when more than one resolved location is available.{known_refs}"
        )
    if capability_registry is not None:
        contract_errors, schema = _manifest_contract_errors(
            request, capability_registry
        )
        contract_errors = contract_errors[:4]
        if contract_errors and isinstance(schema, dict):
            contract_errors.append(
                _contract_hint(
                    schema,
                    _declared_operations(capability_registry, request.capability_id),
                )
            )
        errors.extend(contract_errors)
    return errors[:8]


###############################################################################
def _declared_operations(
    capability_registry: CapabilityRegistry, capability_id: str
) -> list[str]:
    contract = capability_registry.execution_contract(capability_id)
    raw = contract.get("supported_operations")
    if not isinstance(raw, list):
        return []
    return [str(item) for item in cast(list[Any], raw) if str(item).strip()]


###############################################################################
def _manifest_contract_errors(
    request: ExecuteCapabilityInput,
    capability_registry: CapabilityRegistry,
) -> tuple[list[str], dict[str, Any] | None]:
    """Check operation and arguments against the chosen capability's manifest."""

    try:
        schema = capability_registry.argument_schema(request.capability_id)
    except Exception:
        return [
            "The selected capability does not expose a usable argument schema."
        ], None
    errors: list[str] = []
    operations = _declared_operations(capability_registry, request.capability_id)
    if (
        request.operation is not None
        and operations
        and request.operation.strip().casefold()
        not in {item.casefold() for item in operations}
    ):
        errors.append(
            f"operation '{request.operation}' is not declared by this capability."
        )
    if isinstance(schema.get("properties"), dict):
        # Declared names are the whole contract: unknown keys are never forwarded.
        schema = {**schema, "additionalProperties": False}
    errors.extend(
        _json_schema_errors(
            _manifest_arguments(request.arguments), schema, path="arguments"
        )
    )
    return errors, schema


###############################################################################
def _contract_hint(schema: dict[str, Any], operations: list[str]) -> str:
    """Compact allowed operations and parameters for a corrective retry."""

    properties = schema.get("properties")
    required = {
        str(item)
        for item in cast(list[Any], schema.get("required") or [])
        if isinstance(item, str)
    }
    parts: list[str] = []
    if isinstance(properties, dict):
        for name, raw in list(cast(dict[str, Any], properties).items())[:24]:
            spec = cast(dict[str, Any], raw) if isinstance(raw, dict) else {}
            detail = [str(spec["type"])] if isinstance(spec.get("type"), str) else []
            if isinstance(spec.get("enum"), list):
                detail.append("one of " + "|".join(str(v) for v in spec["enum"][:12]))
            for bound, label in (("minimum", ">="), ("maximum", "<=")):
                if bound in spec:
                    detail.append(f"{label}{spec[bound]}")
            for key in ("unit", "units"):
                if isinstance(spec.get(key), str):
                    detail.append(f"unit {spec[key]}")
            if "default" in spec:
                detail.append(f"default {spec['default']}")
            if name in required:
                detail.append("required")
            parts.append(f"{name} ({', '.join(detail)})" if detail else str(name))
    return (
        "Allowed operations: "
        + (", ".join(operations[:12]) or "none declared")
        + ". Allowed arguments: "
        + ("; ".join(parts) or "none")
        + "."
    )


###############################################################################
def _manifest_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    """Remove route-owned aliases before applying the manifest schema."""

    owned = {
        "sampling",
        "bbox",
        "end",
        "end_time",
        "end_time_iso",
        "latitude",
        "location_ref",
        "location_refs",
        "longitude",
        "radius",
        "start",
        "start_time",
        "start_time_iso",
        "temporal_mode",
        "temporal_scope",
        "time",
        "live",
    }
    return {
        str(key): value
        for key, value in arguments.items()
        if str(key).strip().casefold() not in owned
    }


###############################################################################
def _json_schema_errors(value: Any, schema: Any, *, path: str) -> list[str]:
    """Validate the bounded manifest subset used at the execute boundary."""

    if not isinstance(schema, dict):
        return ["arguments: the capability argument schema is invalid."]
    schema = cast(JsonSchema, schema)
    errors: list[str] = []
    if "const" in schema and value != schema["const"]:
        errors.append(f"{path}: value must equal the manifest constant.")
    enum = schema.get("enum")
    if isinstance(enum, list) and value not in cast(list[JsonValue], enum):
        errors.append(f"{path}: value is not in the manifest enum.")
    schema_type = cast(str | list[str] | None, schema.get("type"))
    if isinstance(schema_type, list):
        if not any(_json_type_matches(value, item) for item in schema_type):
            errors.append(f"{path}: value has the wrong type.")
            return errors
    elif isinstance(schema_type, str) and not _json_type_matches(value, schema_type):
        errors.append(f"{path}: value must be a {schema_type}.")
        return errors

    if isinstance(value, dict):
        object_value = cast(dict[str, JsonValue], value)
        raw_properties = schema.get("properties")
        properties = (
            cast(JsonSchema, raw_properties) if isinstance(raw_properties, dict) else {}
        )
        raw_required = schema.get("required")
        required = (
            cast(list[str], raw_required) if isinstance(raw_required, list) else []
        )
        for name in required[:32]:
            if name not in object_value:
                errors.append(f"{path}.{name}: required value is missing.")
        if schema.get("additionalProperties") is False:
            for name in object_value:
                if name not in properties:
                    errors.append(f"{path}.{name}: additional property is not allowed.")
        for name, child in object_value.items():
            child_schema = properties.get(name)
            if child_schema is not None:
                errors.extend(
                    _json_schema_errors(child, child_schema, path=f"{path}.{name}")
                )
    if isinstance(value, list):
        array_value = cast(list[JsonValue], value)
        min_items = schema.get("minItems")
        max_items = schema.get("maxItems")
        if isinstance(min_items, int) and len(array_value) < min_items:
            errors.append(f"{path}: too few items.")
        if isinstance(max_items, int) and len(array_value) > max_items:
            errors.append(f"{path}: too many items.")
        item_schema = schema.get("items")
        if item_schema is not None:
            for index, child in enumerate(array_value[:32]):
                errors.extend(
                    _json_schema_errors(child, item_schema, path=f"{path}[{index}]")
                )
    if isinstance(value, str):
        min_length = schema.get("minLength")
        max_length = schema.get("maxLength")
        if isinstance(min_length, int) and len(value) < min_length:
            errors.append(f"{path}: string is too short.")
        if isinstance(max_length, int) and len(value) > max_length:
            errors.append(f"{path}: string is too long.")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        minimum = schema.get("minimum")
        maximum = schema.get("maximum")
        if isinstance(minimum, (int, float)) and value < minimum:
            errors.append(
                f"{path}: number {value} is outside the valid range (minimum {minimum})."
            )
        if isinstance(maximum, (int, float)) and value > maximum:
            errors.append(
                f"{path}: number {value} is outside the valid range (maximum {maximum})."
            )
        exclusive_minimum = schema.get("exclusiveMinimum")
        if (
            isinstance(exclusive_minimum, (int, float))
            and not isinstance(exclusive_minimum, bool)
            and value <= exclusive_minimum
        ):
            errors.append(
                f"{path}: number {value} is outside the valid range (greater than {exclusive_minimum})."
            )
        exclusive_maximum = schema.get("exclusiveMaximum")
        if (
            isinstance(exclusive_maximum, (int, float))
            and not isinstance(exclusive_maximum, bool)
            and value >= exclusive_maximum
        ):
            errors.append(
                f"{path}: number {value} is outside the valid range (less than {exclusive_maximum})."
            )
    return errors[:8]


###############################################################################
def _json_type_matches(value: Any, schema_type: Any) -> bool:
    if schema_type == "object":
        return isinstance(value, dict)
    if schema_type == "array":
        return isinstance(value, list)
    if schema_type == "string":
        return isinstance(value, str)
    if schema_type == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if schema_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if schema_type == "boolean":
        return isinstance(value, bool)
    if schema_type == "null":
        return value is None
    return True


###############################################################################
def _execute_argument_schema_provider(
    capability_registry: CapabilityRegistry,
) -> Any:
    def provide(
        request: ExecuteCapabilityInput, _state: AgentRunState
    ) -> dict[str, Any] | None:
        try:
            return dict(capability_registry.argument_schema(request.capability_id))
        except Exception:
            return None

    return provide


###############################################################################
def _source_parameters(
    capability_registry: CapabilityRegistry, state: AgentRunState
) -> dict[str, dict[str, Any]] | None:
    """Spell out the shortlisted sources, so none needs a describe step first.

    Returns nothing when the shortlist is empty, too long to spell out, or
    holds a source without a usable manifest.
    """

    capability_ids = state.capability_ids
    if not 0 < len(capability_ids) <= MAX_INLINE_SOURCES:
        return None
    cards: list[str] = []
    schemas: dict[str, JsonSchema] = {}
    for capability_id in capability_ids:
        capability = capability_registry.get_capability(capability_id)
        if capability is None:
            return None
        try:
            schemas[capability_id] = capability_registry.argument_schema(capability_id)
        except CapabilityArgumentSchemaError:
            return None
        cards.append(_source_card(capability))
    declared = [_declared_operations(capability_registry, item) for item in schemas]
    # Offer only what validation accepts; a source that declares nothing takes any.
    operations = list(dict.fromkeys(chain.from_iterable(declared)))
    return {
        "capability_id": {
            "type": "string",
            "description": "The source to query:\n" + "\n".join(cards),
        },
        "operation": {
            "type": "string",
            "description": "One of the operations listed for the source.",
            **({"enum": operations} if all(declared) else {}),
        },
        "arguments": _shared_argument_schema(schemas),
    }


###############################################################################
def _source_card(capability: dict[str, Any]) -> str:
    """One line with what decides whether and how a source is queried."""

    contract = normalized_execution_contract(capability)
    summary = str(capability.get("summary") or capability.get("description") or "")
    facts = [
        ("operations", contract["supported_operations"]),
        ("scopes", contract["supported_scope_kinds"]),
        ("time", contract["temporal_modes"]),
        ("aggregations", contract["supported_aggregations"]),
        ("coverage", [contract["coverage"]] if contract["coverage"] else []),
        # Only imagery-backed sources limit how far values can be queried.
        (
            "values",
            []
            if contract["numeric_query"] == "numeric"
            else [contract["numeric_query"]],
        ),
        ("limits", [" ".join(contract["limitations"])[:240]]),
    ]
    return f"- {capability['id']}: {summary[:160]} " + "; ".join(
        f"{label}: {', '.join(values)}" for label, values in facts if any(values)
    )


###############################################################################
def _shared_argument_schema(schemas: dict[str, JsonSchema]) -> JsonSchema:
    """Merge the sources' argument schemas, naming what only some accept."""

    variants: dict[str, dict[str, list[str]]] = {}
    for capability_id, schema in schemas.items():
        # Names the server binds from the route are not the model's to set.
        for name, spec in _manifest_arguments(
            json_object(schema["properties"])
        ).items():
            encoded = json.dumps(spec, sort_keys=True)
            variants.setdefault(name, {}).setdefault(encoded, []).append(capability_id)
    properties: JsonSchema = {}
    for name, by_spec in variants.items():
        specs = [json_object(json.loads(encoded)) for encoded in by_spec]
        accepting = {item for ids in by_spec.values() for item in ids}
        others = [item for item in schemas if item not in accepting]
        spec: JsonSchema = specs[0]
        notes: list[str] = []
        if len(by_spec) > 1:
            # Each source's own limits are enforced when it is executed.
            types = {str(item.get("type")) for item in specs}
            spec = {"type": types.pop()} if len(types) == 1 else {}
            notes = [f"{', '.join(ids)}: {text}." for text, ids in by_spec.items()]
        if others:
            notes.append(
                f"Not for {', '.join(others)}."
                if len(others) < len(accepting)
                else f"Only for {', '.join(sorted(accepting))}."
            )
        if notes:
            spec["description"] = " ".join(
                [str(spec.get("description") or ""), *notes]
            ).strip()
        properties[name] = spec
    merged: JsonSchema = {
        "type": "object",
        "additionalProperties": False,
        "properties": properties,
    }
    required = [
        name
        for name in properties
        if all(name in json_array(item.get("required")) for item in schemas.values())
    ]
    if required:
        merged["required"] = list(required)
    return merged


###############################################################################
def _evidence_semantic_validator(request: Any, state: AgentRunState) -> list[str]:
    refs = list(getattr(request, "evidence_ref", None) and [request.evidence_ref] or [])
    refs.extend(getattr(request, "evidence_refs", []) or [])
    missing = [str(ref) for ref in refs if str(ref) not in state.evidence_refs]
    return [f"Unknown evidence reference: {ref}." for ref in missing[:8]]


###############################################################################
def _provider_layer_semantic_validator(
    request: ProviderLayerDiscoveryInput, state: AgentRunState
) -> list[str]:
    allowed = state.policy_constraints.get("allowed_provider_ids")
    if is_json_array(allowed) and allowed:
        normalized = request.provider_id.casefold()
        permitted = {str(item).casefold() for item in allowed}
        if normalized not in permitted:
            return ["provider_id is outside the validated provider allowlist."]
    return []


###############################################################################
def _describe_semantic_validator(
    request: DescribeCapabilityInput, state: AgentRunState
) -> list[str]:
    if not state.capability_ids:
        return [
            "No capability shortlist exists yet; call discover_geospatial_capabilities first."
        ]
    if request.capability_id not in state.capability_ids:
        return [
            "capability_id is outside the validated route shortlist; use one of: "
            + ", ".join(state.capability_ids[:12])
            + "."
        ]
    return []


__all__ = ["register_agent_tools"]

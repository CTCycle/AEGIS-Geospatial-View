from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.domain.agent.capability_domains import CapabilityDomain
from server.domain.agent.capability_route import (
    RenderObservation,
    AgentAnalysisIntent,
    AgentGoal,
    AgentPhase,
    AgentRunState,
    CapabilityRoute,
    CompletionContract,
)
from server.domain.agent.decision import ResolvedLocation
from server.domain.agent.tool_result import ToolExecutionMetadata, ToolResult
from server.contracts.geospatial import (
    GeospatialProviderLayerDescriptor,
    GeospatialProviderLayersResponse,
)
from server.services.agent.run_obligations import compile_native_goal
from server.services.agent.capability_execution import ToolExecutionContext
from server.services.agent.completion import uncovered_route_targets
from server.services.agent.native_tools import MAX_INLINE_SOURCES
from server.services.agent.native_tools import register_agent_tools
from server.services.agent.native_tools import _execute_capability_handler
from server.services.agent.native_tools import _bind_execute_request
from server.services.agent.native_tools import _lower_execution_extent
from server.services.geospatial.providers.base import safe_request_params
from server.services.agent.native_tools import _location_for_request
from server.services.agent.native_tools import _capability_semantic_validator
from server.services.agent.native_tools import _map_plan_semantic_validator
from server.services.agent.native_tools import _with_rejected_layers
from server.services.agent.policy_engine import PolicyEngine
from server.services.agent.tool_definitions import (
    ApplyMapPlanInput,
    ExecuteCapabilityInput,
    ExecuteCapabilityToolInput,
    InspectEvidenceInput,
)
from server.services.agent.tool_definitions import ProviderLayerDiscoveryInput
from server.services.agent.tool_handlers.provider_layers import ProviderLayerToolHandler
from server.services.agent.tool_registry import ToolRegistry
from server.services.geospatial.capability_registry import CapabilityRegistry


###############################################################################
class FakeCapabilityRegistry:
    # -------------------------------------------------------------------------
    def get_capability(self, capability_id: str) -> dict[str, Any] | None:
        if capability_id == "places:hospitals":
            return {
                "id": capability_id,
                "name": "Hospitals",
                "provider": "overpass",
                "capabilityKind": "search-index",
            }
        return None

    # -------------------------------------------------------------------------
    def execution_contract(self, capability_id: str) -> dict[str, Any]:
        return {"capability_id": capability_id, "render_support": "vector"}

    # -------------------------------------------------------------------------
    def argument_schema(self, capability_id: str) -> dict[str, Any]:
        return {
            "type": "object",
            "additionalProperties": False,
            "required": ["query"],
            "properties": {"query": {"type": "string", "minLength": 1}},
        }

    # -------------------------------------------------------------------------
    def shortlist(self, **_kwargs: Any) -> list[dict[str, Any]]:
        return [self.get_capability("places:hospitals")]  # type: ignore[list-item]

    # -------------------------------------------------------------------------
    def list_basemaps(self) -> list[dict[str, Any]]:
        return [
            {"id": "osm_default"},
            {"id": "esri_world_imagery"},
            {"id": "osm_dark"},
        ]


###############################################################################
class FakeRuntimeRegistry:
    # -------------------------------------------------------------------------
    def is_enabled(self, _capability_id: str) -> bool:
        return True

    # -------------------------------------------------------------------------
    def supports_mode(self, _capability_id: str, _mode: str) -> bool:
        return True

    # -------------------------------------------------------------------------
    def access_available(self, _capability_id: str) -> bool:
        return True


###############################################################################
class FakeResolver:
    # -------------------------------------------------------------------------
    async def resolve_location_signals(self, _signals: Any, _memory: Any) -> Any:
        raise AssertionError("location resolution is not part of exposure tests")


###############################################################################
class FakeEvidenceRepository:
    pass


###############################################################################
class FakeCapabilityExecutionService:
    # -------------------------------------------------------------------------
    def __init__(self) -> None:
        self.capability_registry = SimpleNamespace(execution_contract=lambda _id: {})
        self.context: ToolExecutionContext | None = None
        self.request: ExecuteCapabilityInput | None = None

    # -------------------------------------------------------------------------
    async def execute_capability(
        self,
        _request: ExecuteCapabilityInput,
        context: ToolExecutionContext,
        *,
        location: ResolvedLocation | None = None,
        date_fallback_text: str | None = None,
    ) -> ToolResult:
        self.context = context
        self.request = _request
        self.date_fallback_text = date_fallback_text
        return ToolResult(
            call_id=context.call_id,
            tool_name="execute_geospatial_capability",
            status="success",
            summary="ok",
            metadata=ToolExecutionMetadata(duration_ms=0),
        )


###############################################################################
def _registry(capability_registry: Any = None) -> ToolRegistry:
    runtime = FakeRuntimeRegistry()
    registry = ToolRegistry(runtime_registry=runtime)  # type: ignore[arg-type]
    register_agent_tools(
        registry,
        capability_registry=capability_registry or FakeCapabilityRegistry(),
        runtime_registry=runtime,  # type: ignore[arg-type]
        provider_registry=object(),  # type: ignore[arg-type]
        evidence_repository=FakeEvidenceRepository(),  # type: ignore[arg-type]
        location_resolver=FakeResolver(),  # type: ignore[arg-type]
        geospatial_api_service=object(),  # type: ignore[arg-type]
    )
    return registry


###############################################################################
def _state() -> AgentRunState:
    return AgentRunState(
        request_id="request-1",
        conversation_id="conversation-1",
        phase=AgentPhase.ROUTE_REQUEST,
        user_message="show hospitals",
    )


###############################################################################
@pytest.mark.parametrize("task_mode", ["answer", "clarify"])
def test_answer_and_clarify_routes_expose_no_execution_tools(task_mode: str) -> None:
    registry = _registry()
    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.CONVERSATION,
        task_mode=task_mode,  # type: ignore[arg-type]
        presentation="text",
        location_mode="none",
        clarification_question=(
            "Which source should I use?" if task_mode == "clarify" else None
        ),
    )
    state.phase = AgentPhase.BUILD_TOOL_CONTEXT

    assert registry.expose(state) == []


###############################################################################
def test_apply_map_plan_describes_only_canonical_basemap_ids() -> None:
    registry = _registry()
    tool = registry.get("apply_map_plan")

    assert tool is not None
    assert "enumerated canonical basemap IDs" in tool.definition.description
    schema = tool.definition.parameters_json_schema
    assert "$ref" not in json.dumps(schema)
    basemap_schema = next(
        variant
        for variant in schema["properties"]["actions"]["items"]["oneOf"]
        if variant["properties"]["action"].get("const") == "set_basemap"
    )
    assert basemap_schema["properties"]["capability_id"]["enum"] == [
        "esri_world_imagery",
        "osm_dark",
        "osm_default",
    ]


###############################################################################
def test_route_request_schema_inlines_enums_and_nested_scopes() -> None:
    tool = _registry().get("route_request")

    assert tool is not None
    schema = tool.definition.parameters_json_schema
    assert "$ref" not in json.dumps(schema)
    assert "$defs" not in schema
    assert schema["properties"]["primary_domain"]["enum"] == [
        domain.value for domain in CapabilityDomain
    ]


###############################################################################
def test_map_only_routes_expose_map_preparation_without_data_execution() -> None:
    registry = _registry()
    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.MAP_RENDERING,
        task_mode="execute",
        presentation="map",
        location_mode="target",
        capability_queries=["Vermont state map"],
    )
    state.phase = AgentPhase.BUILD_TOOL_CONTEXT
    state.capability_ids = ["places:hospitals"]
    state.location_refs["vermont, united states"] = ResolvedLocation(
        label="Vermont, United States",
        latitude=44.0,
        longitude=-72.7,
    )

    exposed = {tool.name for tool in registry.expose(state)}

    assert "apply_map_plan" in exposed
    assert "execute_geospatial_capability" not in exposed


###############################################################################
@pytest.mark.parametrize(
    ("target", "satisfied"),
    [
        ("Springfield, Illinois", True),
        ("Springfield Illinois", True),
        ("Illinois", False),
    ],
)
def test_route_target_answers_to_a_more_qualified_resolved_key(
    target: str, satisfied: bool
) -> None:
    registry = _registry()
    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.PLACE_SEARCH,
        task_mode="execute",
        presentation="map",
        location_mode="target",
        target_refs=[target],
    )
    state.phase = AgentPhase.BUILD_TOOL_CONTEXT
    state.location_refs["springfield, illinois, united states"] = ResolvedLocation(
        label="Springfield, Sangamon County, Illinois, United States",
        latitude=39.8,
        longitude=-89.64,
    )

    exposed = {tool.name for tool in registry.expose(state)}

    assert ("apply_map_plan" in exposed) is satisfied
    assert ("resolve_geospatial_location" in exposed) is not satisfied


###############################################################################
def test_new_route_target_location_mode_resolution_even_with_active_map() -> None:
    registry = _registry()
    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.MAP_STATE,
        task_mode="execute",
        presentation="map",
        location_mode="target",
        target_refs=["Salta, Argentina"],
    )
    state.phase = AgentPhase.BUILD_TOOL_CONTEXT
    state.active_map_session = SimpleNamespace(  # type: ignore[assignment]
        resolved_location=ResolvedLocation(
            label="Vermont, United States", latitude=44.0, longitude=-72.7
        ),
        overlay_collection=SimpleNamespace(instances=[]),
    )
    state.location_refs = {
        "vermont, united states": ResolvedLocation(
            label="Vermont, United States", latitude=44.0, longitude=-72.7
        )
    }

    exposed = {tool.name for tool in registry.expose(state)}

    assert "resolve_geospatial_location" in exposed


###############################################################################
@pytest.mark.parametrize(
    ("target", "exposed_resolver"),
    [("Potsdam", True), ("Berlin", False), ("city centre", False), ("Traffic", False)],
)
def test_viewport_change_naming_a_new_place_can_resolve_it(
    target: str, exposed_resolver: bool
) -> None:
    registry = _registry()
    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.MAP_STATE,
        task_mode="execute",
        presentation="map",
        location_mode="none",
        operation="pan",
        target_refs=[target],
    )
    state.phase = AgentPhase.BUILD_TOOL_CONTEXT
    state.active_map_session = SimpleNamespace(  # type: ignore[assignment]
        resolved_location=ResolvedLocation(
            label="Berlin, Germany", latitude=52.52, longitude=13.4
        ),
        overlay_collection=SimpleNamespace(
            instances=[
                SimpleNamespace(
                    instance_id="traffic-1", capability_id="traffic", label="Traffic"
                )
            ]
        ),
    )

    exposed = {tool.name for tool in registry.expose(state)}

    # The map plan follows once the named place has been resolved.
    assert ("resolve_geospatial_location" in exposed) is exposed_resolver
    assert ("apply_map_plan" in exposed) is not exposed_resolver


###############################################################################
def test_follow_up_target_spelled_as_resolved_label_needs_no_new_resolution() -> None:
    # The first turn resolved "Zurich" and "Lisbon"; a follow-up route names
    # them by their resolved labels.  They are already known locations.
    registry = _registry()
    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.DATA_RETRIEVAL,
        secondary_domains=(CapabilityDomain.MAP_RENDERING,),
        task_mode="execute",
        presentation="map",
        location_mode="target",
        operation="add_layer",
        target_refs=["Zurich, Switzerland", "Lisbon, Portugal"],
        capability_queries=["precipitation radar"],
    )
    state.phase = AgentPhase.BUILD_TOOL_CONTEXT
    state.capability_ids = ["traffic"]
    state.location_refs = {
        "zurich": ResolvedLocation(
            label="Zurich, Switzerland", latitude=47.37, longitude=8.54
        ),
        "lisbon": ResolvedLocation(
            label="Lisbon, Portugal", latitude=38.71, longitude=-9.14
        ),
    }

    exposed = {tool.name for tool in registry.expose(state)}

    assert "resolve_geospatial_location" not in exposed
    assert "execute_geospatial_capability" in exposed


###############################################################################
def test_active_map_layer_lifecycle_exposes_only_map_plan_for_mutation() -> None:
    registry = _registry()
    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.MAP_STATE,
        task_mode="execute",
        presentation="map",
        location_mode="none",
        operation="remove_layer",
        target_refs=["earthquake layer"],
    )
    state.phase = AgentPhase.BUILD_TOOL_CONTEXT
    state.active_map_session = object()  # type: ignore[assignment]

    exposed = {tool.name for tool in registry.expose(state)}

    assert "apply_map_plan" in exposed
    assert "transform_evidence" not in exposed
    assert "inspect_evidence" not in exposed
    assert "discover_geospatial_capabilities" not in exposed


###############################################################################
def test_free_text_operation_on_a_named_map_layer_uses_the_current_map() -> None:
    registry = _registry()
    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.MAP_STATE,
        task_mode="execute",
        presentation="map",
        location_mode="target",
        operation="hide",
        target_refs=["EMSC Earthquakes"],
    )
    state.phase = AgentPhase.BUILD_TOOL_CONTEXT
    state.active_map_session = SimpleNamespace(  # type: ignore[assignment]
        overlay_collection=SimpleNamespace(
            instances=[
                SimpleNamespace(
                    instance_id="evidence:ev-1:emsc_earthquakes",
                    capability_id="emsc_earthquakes",
                    label="EMSC Earthquakes",
                )
            ]
        )
    )

    exposed = {tool.name for tool in registry.expose(state)}

    assert "apply_map_plan" in exposed
    assert "resolve_geospatial_location" not in exposed


###############################################################################
def test_comparison_keeps_execution_open_until_every_target_has_data() -> None:
    registry = _registry()
    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.DATA_RETRIEVAL,
        task_mode="execute",
        presentation="text",
        location_mode="target",
        capability_queries=["current temperature"],
        target_refs=["Paris", "Berlin"],
    )
    state.phase = AgentPhase.BUILD_TOOL_CONTEXT
    state.capability_ids = ["places:hospitals"]
    state.location_refs = {
        "paris": ResolvedLocation(
            label="Paris, France", latitude=48.85, longitude=2.35
        ),
        "berlin": ResolvedLocation(
            label="Berlin, Germany", latitude=52.52, longitude=13.4
        ),
    }

    def executed(location_ref: str, *, data_valid: bool = True) -> ToolResult:
        return ToolResult(
            call_id=f"execute-{location_ref}",
            tool_name="execute_geospatial_capability",
            status="success",
            summary="ok",
            data={
                "kind": "weather_forecast",
                "hourly_forecast": [{"time": "2026-10-23T12:00", "temperature_2m": 12}],
                "query": {"location_ref": location_ref},
            },
            metadata=ToolExecutionMetadata(
                duration_ms=0,
                capability_id="places:hospitals",
                result_type="weather_forecast",
                coverage={"data_valid": data_valid},
            ),
        )

    state.tool_results.append(executed("paris", data_valid=False))
    state.tool_results.append(executed("berlin"))
    assert uncovered_route_targets(state) == ["Paris"]

    # The model may name a target by its route spelling, not the stored key.
    state.tool_results.clear()
    state.tool_results.extend([executed("Paris"), executed("Berlin")])
    assert uncovered_route_targets(state) == []

    state.tool_results.clear()
    state.tool_results.append(executed("paris"))
    assert uncovered_route_targets(state) == ["Berlin"]
    assert "execute_geospatial_capability" in {
        tool.name for tool in registry.expose(state)
    }

    state.tool_results.append(executed("berlin"))
    # Render preparation restores the compact checkpoint, not raw results.
    state = AgentRunState.from_checkpoint(state.checkpoint())
    assert uncovered_route_targets(state) == []
    assert "execute_geospatial_capability" not in {
        tool.name for tool in registry.expose(state)
    }


###############################################################################
def test_current_calendar_day_does_not_become_a_rolling_previous_day() -> None:
    state = _state()
    state.goal = AgentGoal(
        goal="Rainfall today",
        task_mode="execute",
        presentation="text",
        operation="inspect",
        location_mode="none",
        temporal_scope={"mode": "current", "granularity": "day"},
    )
    bound = _bind_execute_request(
        ExecuteCapabilityInput(capability_id="weather"), state
    )
    assert bound.start_time_iso is None
    assert bound.temporal_mode == "current"
    state.goal = state.goal.model_copy(
        update={
            "temporal_scope": {"mode": "historical", "granularity": "day"},
        }
    )
    assert (
        _bind_execute_request(
            ExecuteCapabilityInput(capability_id="weather"), state
        ).start_time_iso
        is not None
    )


###############################################################################
def test_forecast_day_binding_looks_ahead_instead_of_back() -> None:
    state = _state()
    state.goal = AgentGoal(
        goal="Rainfall tomorrow",
        task_mode="execute",
        presentation="text",
        operation="inspect",
        location_mode="none",
        temporal_scope={"mode": "forecast", "granularity": "day"},
    )
    before = datetime.now(UTC)

    bound = _bind_execute_request(
        ExecuteCapabilityInput(capability_id="weather"), state
    )

    assert bound.start_time_iso is not None and bound.end_time_iso is not None
    start = datetime.fromisoformat(bound.start_time_iso)
    end = datetime.fromisoformat(bound.end_time_iso)
    assert start >= before
    assert end - start == timedelta(days=1)


###############################################################################
def test_a_viewport_correction_keeps_the_layers_of_the_rejected_map() -> None:
    state = _state()
    layer = {
        "action": "add_evidence_layer",
        "capability_id": "places:hospitals",
        "evidence_ref": "evidence-rome",
        "visible": True,
        "opacity": 1.0,
    }
    state.tool_results = [
        ToolResult(
            call_id="plan-1",
            tool_name="apply_map_plan",
            status="success",
            summary="ok",
            data={"layers": [layer]},
            metadata=ToolExecutionMetadata(duration_ms=0),
        )
    ]
    correction = ApplyMapPlanInput.model_validate(
        {"actions": [{"action": "set_viewport", "strategy": "fit_evidence"}]}
    )
    assert _with_rejected_layers(correction, state) is correction

    state.render_observations = [
        RenderObservation(
            map_session_id="map-1",
            collection_revision=1,
            attempt=1,
            status="failed",
            recovery="revise_map",
        )
    ]
    corrected = _with_rejected_layers(correction, state)
    assert [action.action for action in corrected.actions] == [
        "add_evidence_layer",
        "set_viewport",
    ]


###############################################################################
def test_comparison_map_must_show_a_layer_for_every_target() -> None:
    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.DATA_RETRIEVAL,
        task_mode="execute",
        presentation="map",
        location_mode="target",
        capability_queries=["current temperature"],
        target_refs=["Paris", "Berlin"],
    )
    state.completion_contract = CompletionContract(
        operation="compare",
        data_requirement="provider_data",
        requirements=["required_data_retrieved", "map_candidate_prepared"],
        evidence_required=True,
        map_preparation_required=True,
    )
    state.capability_ids = ["places:hospitals"]
    state.location_refs = {
        "paris": ResolvedLocation(
            label="Paris, France", latitude=48.85, longitude=2.35
        ),
        "berlin": ResolvedLocation(
            label="Berlin, Germany", latitude=52.52, longitude=13.4
        ),
    }
    for key in ("paris", "berlin"):
        state.evidence_refs.append(f"evidence-{key}")
        state.tool_results.append(
            ToolResult(
                call_id=f"execute-{key}",
                tool_name="execute_geospatial_capability",
                status="success",
                summary="ok",
                data={"query": {"location_ref": key}},
                evidence_refs=[f"evidence-{key}"],
                metadata=ToolExecutionMetadata(
                    duration_ms=0,
                    capability_id="places:hospitals",
                    coverage={"data_valid": True},
                ),
            )
        )

    def plan(*keys: str) -> ApplyMapPlanInput:
        return ApplyMapPlanInput.model_validate(
            {
                "actions": [
                    {
                        "action": "add_evidence_layer",
                        "evidence_ref": f"evidence-{key}",
                        "capability_id": "places:hospitals",
                    }
                    for key in keys
                ],
            }
        )

    errors = _map_plan_semantic_validator(plan("berlin"), state)
    assert any("Missing: Paris" in error for error in errors)
    assert _map_plan_semantic_validator(plan("paris", "berlin"), state) == []


###############################################################################
def test_compiled_measurement_requirement_exposes_measure_tool_with_one_location() -> (
    None
):
    registry = _registry()
    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.DATA_RETRIEVAL,
        task_mode="execute",
        presentation="text",
        location_mode="target",
        capability_queries=["distance"],
        target_refs=["Paris"],
    )
    state.phase = AgentPhase.BUILD_TOOL_CONTEXT
    state.location_refs = {
        "paris": ResolvedLocation(
            label="Paris, France", latitude=48.85, longitude=2.35
        ),
    }
    assert "measure_geospatial" not in {tool.name for tool in registry.expose(state)}

    state.completion_requirements = ["measurement_computed"]

    assert "measure_geospatial" in {tool.name for tool in registry.expose(state)}


###############################################################################
def test_analysis_follow_up_can_investigate_a_derived_point_inside_the_area() -> None:
    registry = _registry()
    state = _state()
    route = CapabilityRoute(
        primary_domain=CapabilityDomain.DATA_RETRIEVAL,
        secondary_domains=[CapabilityDomain.SPATIAL_ANALYSIS],
        task_mode="execute",
        presentation="text",
        location_mode="search_area",
        analysis={
            "kind": "rank",
            "metric": "magnitude",
            "order": "descending",
            "top_k": 1,
        },
        capability_queries=["earthquakes", "current weather"],
        target_refs=["Europe"],
    )
    state.route = route
    compile_native_goal(state, route)
    state.phase = AgentPhase.BUILD_TOOL_CONTEXT
    state.capability_ids = ["places:hospitals"]
    state.location_refs["europe"] = ResolvedLocation(
        label="Europe", latitude=50.0, longitude=10.0, bbox=[-25.0, 34.0, 45.0, 72.0]
    )
    state.tool_results += [
        ToolResult(
            call_id="quakes",
            tool_name="execute_geospatial_capability",
            status="success",
            summary="ok",
            metadata=ToolExecutionMetadata(
                duration_ms=0, capability_id="places:hospitals"
            ),
        ),
        ToolResult(
            call_id="rank",
            tool_name="transform_evidence",
            status="success",
            summary="ok",
            data={"located_record_count": 1},
            metadata=ToolExecutionMetadata(duration_ms=0),
        ),
    ]

    exposed = {tool.name for tool in registry.expose(state)}
    assert {
        "resolve_geospatial_location",
        "discover_geospatial_capabilities",
    } <= exposed

    for key, latitude, longitude in (
        ("38.1, 20.5", 38.1, 20.5),
        ("10.0, -60.0", 10.0, -60.0),
    ):
        state.location_refs[key] = ResolvedLocation(
            label=key, latitude=latitude, longitude=longitude
        )
        state.tool_results.append(
            ToolResult(
                call_id=f"resolve-{key}",
                tool_name="resolve_geospatial_location",
                status="success",
                summary="ok",
                data={"target_id": key},
                metadata=ToolExecutionMetadata(duration_ms=0),
            )
        )

    def location_errors(location_ref: str) -> list[str]:
        request = ExecuteCapabilityInput(
            capability_id="places:hospitals", location_ref=location_ref
        )
        return [
            error
            for error in _capability_semantic_validator(request, state)
            if "location_ref" in error
        ]

    assert location_errors("38.1, 20.5") == []
    assert location_errors("10.0, -60.0") != []
    bound = _bind_execute_request(
        ExecuteCapabilityInput(
            capability_id="places:hospitals", location_ref="38.1, 20.5"
        ),
        state,
    )
    assert "sampling" not in bound.arguments
    state.evidence_refs = ["weather-at-result", "raw-earthquakes"]
    state.tool_results.append(
        ToolResult(
            call_id="follow-up-weather",
            tool_name="execute_geospatial_capability",
            status="success",
            summary="Weather at the epicentre.",
            data={"query": {"location_ref": "38.1, 20.5"}},
            evidence_refs=["weather-at-result"],
            metadata=ToolExecutionMetadata(duration_ms=0),
        )
    )
    plan = ApplyMapPlanInput.model_validate(
        {
            "actions": [
                {
                    "action": "add_evidence_layer",
                    "capability_id": "weather",
                    "evidence_ref": "weather-at-result",
                }
            ],
        }
    )
    assert _map_plan_semantic_validator(plan, state) == []
    raw_plan = plan.model_copy(
        update={
            "actions": [
                plan.actions[0].model_copy(update={"evidence_ref": "raw-earthquakes"})
            ]
        }
    )
    assert any(
        "located derived evidence" in error
        for error in _map_plan_semantic_validator(raw_plan, state)
    )
    # Imagery is context for the result on the same map, never the result itself.
    state.tool_results.append(
        state.tool_results[-1].model_copy(
            update={
                "data": {"result_type": "raster"},
                "evidence_refs": ["raw-earthquakes"],
            }
        )
    )
    assert _map_plan_semantic_validator(raw_plan, state) != []
    both = plan.model_copy(update={"actions": [*plan.actions, *raw_plan.actions]})
    assert _map_plan_semantic_validator(both, state) == []


###############################################################################
@pytest.mark.asyncio
async def test_current_map_view_resolves_to_the_client_reported_viewport() -> None:
    from server.services.agent.tool_definitions import ResolveLocationInput
    from server.services.agent.tool_handlers.location import LocationToolHandler

    handler = LocationToolHandler(resolver=FakeResolver())  # type: ignore[arg-type]
    state = _state()

    missing = await handler.resolve(
        ResolveLocationInput(query="current map view"), state
    )
    assert missing.error is not None and missing.error.recovery == "request_user_input"

    state.map_memory = {
        "current_view": {
            "bounds": [19.0, 36.0, 28.0, 41.5],
            "center": [23.5, 38.75],
            "zoom": 6.2,
            "overlays": [],
            "source": "client_reported",
        }
    }
    resolved = await handler.resolve(
        ResolveLocationInput(target_id="current_map_view"), state
    )

    location = state.location_refs["current_map_view"]
    assert resolved.status == "success"
    assert location.bbox == [19.0, 36.0, 28.0, 41.5]
    assert (location.longitude, location.latitude) == (23.5, 38.75)
    assert _lower_execution_extent({}, location, radius_m=None).kind == "bbox"


###############################################################################
def test_capability_discovery_route_does_not_expose_data_execution() -> None:
    registry = _registry()
    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.PROVIDER_DISCOVERY,
        secondary_domains=[
            CapabilityDomain.PLACE_SEARCH,
            CapabilityDomain.MAP_RENDERING,
        ],
        task_mode="execute",
        presentation="text",
        location_mode="target",
        capability_queries=["geospatial data layers"],
        operation="discover_available_map_data",
        target_refs=["Florence, Italy"],
    )
    state.phase = AgentPhase.BUILD_TOOL_CONTEXT
    state.location_refs["florence, italy"] = ResolvedLocation(
        label="Florence, Tuscany, Italy", latitude=43.7696, longitude=11.2558
    )
    state.capability_ids = ["places:hospitals"]

    exposed = {tool.name for tool in registry.expose(state)}

    assert "describe_geospatial_capability" in exposed
    assert "execute_geospatial_capability" not in exposed

    state.route = state.route.model_copy(update={"presentation": "both"})
    assert "execute_geospatial_capability" in {
        tool.name for tool in registry.expose(state)
    }


###############################################################################
def test_catalog_discovery_remains_exposed_while_a_page_cursor_is_pending() -> None:
    registry = _registry()
    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.PROVIDER_DISCOVERY,
        task_mode="execute",
        presentation="text",
        location_mode="none",
        operation="discover_available_map_data",
    )
    state.phase = AgentPhase.BUILD_TOOL_CONTEXT
    state.capability_ids = ["places:hospitals"]
    state.tool_results.append(
        ToolResult(
            call_id="discover-page-1",
            tool_name="discover_geospatial_capabilities",
            status="success",
            summary="Found 12 eligible capabilities.",
            data={"capabilities": [], "next_cursor": "12", "total": 20},
            metadata=ToolExecutionMetadata(duration_ms=1),
        )
    )

    exposed = {tool.name for tool in registry.expose(state)}

    assert "discover_geospatial_capabilities" in exposed
    assert "execute_geospatial_capability" not in exposed


###############################################################################
@pytest.mark.asyncio
async def test_capability_handler_uses_persisted_run_id_not_request_id() -> None:
    service = FakeCapabilityExecutionService()
    state = _state()
    state.run_id = "run-1"

    result = await _execute_capability_handler(service)(
        ExecuteCapabilityInput(capability_id="places:hospitals"),
        state,
    )

    assert result.status == "success"
    assert service.context is not None
    assert service.context.run_id == "run-1"
    assert service.context.run_id != state.request_id


###############################################################################
class _ThresholdRegistry:
    def execution_contract(self, _capability_id: str) -> dict[str, object]:
        return {
            "threshold_filters": [
                {
                    "filter": "min_magnitude",
                    "bound": "minimum",
                    "terms": ["magnitude", "m"],
                }
            ]
        }


###############################################################################
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("message", "model_filters", "expected"),
    [
        # The model dropped the user's bound.
        ("Show earthquakes of magnitude 5 or higher near Japan.", {}, 5.0),
        # The user's bound wins over a rewritten model value.
        ("Show M6+ earthquakes in Chile.", {"min_magnitude": 4}, 6.0),
        # No stated bound: the model's filter is kept.
        ("Show earthquakes in Chile.", {"min_magnitude": 4}, 4),
    ],
)
async def test_capability_handler_binds_the_threshold_the_user_stated(
    message: str, model_filters: dict[str, object], expected: float
) -> None:
    service = FakeCapabilityExecutionService()
    service.capability_registry = _ThresholdRegistry()  # type: ignore[attr-defined]
    state = _state()
    state.user_message = message

    await _execute_capability_handler(service)(
        ExecuteCapabilityInput(capability_id="usgs_earthquakes", filters=model_filters),
        state,
    )

    assert service.request is not None
    assert service.request.filters["min_magnitude"] == expected


###############################################################################
class _RankRegistry:
    def execution_contract(self, _capability_id: str) -> dict[str, object]:
        return {"rank_orderings": ["magnitude"]}

    def covered_queries(self, _capability_id: str, queries: list[str]) -> list[str]:
        return list(queries)


###############################################################################
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("order", "expected"), [("descending", "magnitude"), ("ascending", None)]
)
async def test_capability_handler_orders_a_ranked_query_by_its_metric(
    order: str, expected: str | None
) -> None:
    # Live 2026-12-06: "the strongest earthquake this week" ranked the 2000
    # newest of 2452 events and named an M6.4 instead of the M7.4.
    service = FakeCapabilityExecutionService()
    service.capability_registry = _RankRegistry()  # type: ignore[attr-defined]
    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.DATA_RETRIEVAL,
        task_mode="execute",
        presentation="text",
        location_mode="none",
        capability_queries=["earthquakes"],
        analysis=AgentAnalysisIntent(kind="rank", metric="magnitude", order=order),
    )

    await _execute_capability_handler(service)(
        ExecuteCapabilityInput(capability_id="usgs_earthquakes"), state
    )

    assert service.request is not None
    assert service.request.arguments.get("order_by") == expected


###############################################################################
@pytest.mark.asyncio
async def test_compatibility_state_has_no_foreign_run_id() -> None:
    service = FakeCapabilityExecutionService()
    state = _state()

    await _execute_capability_handler(service)(
        ExecuteCapabilityInput(capability_id="places:hospitals"),
        state,
    )

    assert service.context is not None
    assert service.context.run_id is None


###############################################################################
def test_execute_binding_preserves_semantics_but_owns_scope_and_coordinates() -> None:
    state = _state()
    state.location_refs["zurich"] = ResolvedLocation(
        label="Zurich", latitude=47.3769, longitude=8.5417
    )
    state.goal = AgentGoal(
        goal="Show hospitals around Zurich tomorrow",
        task_mode="execute",
        presentation="map",
        operation="search",
        location_mode="target",
        target_ids=["zurich"],
        temporal_scope={
            "mode": "forecast",
            "start_time_iso": "2026-09-15T00:00:00Z",
            "end_time_iso": "2026-09-16T00:00:00Z",
        },
        spatial_scope=[
            {"kind": "radius", "relationship": "around", "distance_m": 5000}
        ],
        filters={"amenity": "hospital"},
    )
    bound = _bind_execute_request(
        ExecuteCapabilityInput(
            capability_id="places:hospitals",
            operation="provider_internal_operation",
            location_ref="zurich",
            bbox=[0, 0, 1, 1],
            radius_m=1,
            start_time_iso="1900-01-01T00:00:00Z",
            arguments={
                "latitude": 0,
                "longitude": 0,
                "bbox": [0, 0, 1, 1],
                "start_time_iso": "1900-01-01T00:00:00Z",
                "category": "hospital",
            },
            # A conflicting model filter cannot override the task-owned one.
            filters={"emergency": True, "amenity": "school"},
        ),
        state,
    )

    assert bound.operation == "search"
    assert bound.location_ref == "zurich"
    assert bound.temporal_mode == "forecast"
    assert bound.radius_m == 5000
    assert bound.start_time_iso == "2026-09-15T00:00:00Z"
    assert bound.end_time_iso == "2026-09-16T00:00:00Z"
    assert bound.bbox is not None
    assert bound.bbox[0] < 8.5417 < bound.bbox[2]
    assert bound.bbox[1] < 47.3769 < bound.bbox[3]
    assert bound.arguments == {"category": "hospital", "live": True}
    assert bound.filters == {"amenity": "hospital", "emergency": True}


###############################################################################
def test_execute_binding_lowers_administrative_scope_to_resolved_bbox() -> None:
    state = _state()
    state.location_refs["sicily"] = ResolvedLocation(
        label="Sicily",
        latitude=37.6,
        longitude=14.0,
        bbox=[11.4, 36.6, 15.7, 38.4],
    )
    state.goal = AgentGoal(
        goal="Show satellite imagery in Sicily",
        task_mode="execute",
        presentation="map",
        operation="show_basemap",
        location_mode="target",
        target_ids=["sicily"],
        spatial_scope=[{"kind": "administrative_geometry", "relationship": "in"}],
    )

    bound = _bind_execute_request(
        ExecuteCapabilityInput(
            capability_id="esri_world_imagery",
            location_ref="sicily",
            bbox=[-180, -90, 180, 90],
        ),
        state,
    )

    assert bound.bbox == [11.4, 36.6, 15.7, 38.4]


###############################################################################
def test_execute_binding_lowers_implicit_radius_to_resolved_place_bbox() -> None:
    state = _state()
    state.location_refs["austin, texas"] = ResolvedLocation(
        label="Austin, Travis County, Texas, United States",
        latitude=30.2711286,
        longitude=-97.7436995,
        bbox=[-97.9367663, 30.0985133, -97.5605288, 30.5166255],
    )
    state.goal = AgentGoal(
        goal="Show active water gauges around Austin, Texas",
        task_mode="execute",
        presentation="both",
        operation="retrieve_active_water_gauges",
        location_mode="target",
        target_ids=["USGS water gauges", "Austin, Texas"],
        spatial_scope=[
            {
                "kind": "radius",
                "relationship": "around",
                "target_refs": ["Austin, Texas"],
            }
        ],
    )

    bound = _bind_execute_request(
        ExecuteCapabilityInput(
            capability_id="usgs_water_gauges",
            location_ref="austin, texas",
        ),
        state,
    )

    assert bound.radius_m is None
    assert bound.bbox == [-97.9367663, 30.0985133, -97.5605288, 30.5166255]


###############################################################################
def test_map_plan_allows_location_only_candidate_after_valid_empty_data() -> None:
    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.DATA_RETRIEVAL,
        task_mode="execute",
        presentation="both",
        location_mode="target",
        operation="show",
    )
    state.completion_contract = CompletionContract(
        operation="show",
        data_requirement="provider_data",
        requirements=["required_data_retrieved", "map_candidate_prepared"],
        evidence_required=True,
        map_preparation_required=True,
    )
    state.capability_ids = ["noaa_weather_alerts"]
    state.evidence_refs = ["evidence-empty"]
    state.tool_results.append(
        ToolResult(
            call_id="execute-empty",
            tool_name="execute_geospatial_capability",
            status="valid_empty",
            summary="No active alerts matched the requested extent.",
            evidence_refs=["evidence-empty"],
            metadata=ToolExecutionMetadata(
                capability_id="noaa_weather_alerts",
                result_status="valid_empty",
                duration_ms=0,
            ),
        )
    )

    plan = ApplyMapPlanInput.model_validate(
        {
            "actions": [
                {"action": "set_basemap", "capability_id": "osm_default"},
                {
                    "action": "set_viewport",
                    "strategy": "fit_location",
                    "location_ref": "houston",
                },
            ],
        }
    )

    assert _map_plan_semantic_validator(plan, state) == []


###############################################################################
def test_goal_target_reference_is_required_and_cannot_be_replaced() -> None:
    state = _state()
    state.goal = AgentGoal(
        goal="Show hospitals around Zurich",
        task_mode="execute",
        presentation="text",
        operation="search",
        location_mode="target",
        target_ids=["zurich"],
    )

    errors = _capability_semantic_validator(
        ExecuteCapabilityInput(
            capability_id="places:hospitals",
            location_ref="rome",
        ),
        state,
    )

    assert errors == [
        "location_ref must match an exact target in the validated goal; "
        "another geography will not be substituted."
    ]


###############################################################################
def test_manifest_argument_schema_is_checked_before_execution() -> None:
    state = _state()
    state.capability_ids = ["places:hospitals"]

    errors = _capability_semantic_validator(
        ExecuteCapabilityInput(
            capability_id="places:hospitals",
            arguments={"query": "", "unexpected": True},
        ),
        state,
        capability_registry=FakeCapabilityRegistry(),  # type: ignore[arg-type]
    )

    assert errors[:2] == [
        "arguments.unexpected: additional property is not allowed.",
        "arguments.query: string is too short.",
    ]
    assert errors[2].startswith(
        "Allowed operations: none declared. Allowed arguments: query (string"
    )


###############################################################################
class _MultiOperationRegistry(FakeCapabilityRegistry):
    # -------------------------------------------------------------------------
    def execution_contract(self, capability_id: str) -> dict[str, Any]:
        return {"supported_operations": ["show", "search"]}

    # -------------------------------------------------------------------------
    def argument_schema(self, capability_id: str) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "radius_km": {
                    "type": "number",
                    "minimum": 1,
                    "maximum": 500,
                    "default": 50,
                },
            },
        }


###############################################################################
def _execute_errors(operation: str | None, arguments: dict[str, Any]) -> list[str]:
    state = _state()
    state.capability_ids = ["places:hospitals", "places:clinics", "places:pharmacies"]
    return _capability_semantic_validator(
        ExecuteCapabilityInput(
            capability_id="places:hospitals", operation=operation, arguments=arguments
        ),
        state,
        capability_registry=_MultiOperationRegistry(),  # type: ignore[arg-type]
    )


###############################################################################
def test_unknown_operation_is_rejected_with_the_allowed_list() -> None:
    errors = _execute_errors("teleport", {})

    assert errors[0] == "operation 'teleport' is not declared by this capability."
    assert "Allowed operations: show, search." in errors[1]
    assert "radius_km (number, >=1, <=500, default 50)" in errors[1]


###############################################################################
def test_unknown_or_mistyped_argument_is_rejected_without_declared_additional_properties() -> (
    None
):
    errors = _execute_errors(
        "search", {"radius": "far", "radius_km": "far", "colour": 1}
    )

    assert "arguments.colour: additional property is not allowed." in errors
    assert "arguments.radius_km: value must be a number." in errors


###############################################################################
def test_valid_call_passes_with_several_shortlisted_candidates() -> None:
    assert _execute_errors("Search", {"radius_km": 25}) == []


###############################################################################
def _route() -> CapabilityRoute:
    return CapabilityRoute(
        primary_domain=CapabilityDomain.DATA_RETRIEVAL,
        task_mode="execute",
        presentation="both",
        location_mode="target",
        capability_queries=["hospitals"],
    )


###############################################################################
def test_route_tool_is_hidden_after_bootstrap_and_exposure_is_progressive() -> None:
    registry = _registry()
    state = _state()

    assert [tool.name for tool in registry.expose(state)] == ["route_request"]

    state.route = _route()
    state.phase = AgentPhase.BUILD_TOOL_CONTEXT
    assert {tool.name for tool in registry.expose(state)} == {
        "resolve_geospatial_location"
    }

    state.capability_ids = ["places:hospitals"]
    assert [tool.name for tool in registry.expose(state)] == [
        "resolve_geospatial_location"
    ]

    state.location_refs["zurich"] = ResolvedLocation(
        label="Zurich",
        latitude=47.3769,
        longitude=8.5417,
    )
    # The execute tool spells the source out, so nothing is left to describe.
    assert [tool.name for tool in registry.expose(state)] == [
        "execute_geospatial_capability",
        "apply_map_plan",
    ]

    state.evidence_refs.append("evidence-1")
    state.tool_results.append(
        ToolResult(
            call_id="execute-1",
            tool_name="execute_geospatial_capability",
            status="success",
            summary="Retrieved current evidence.",
            evidence_refs=["evidence-1"],
            metadata=ToolExecutionMetadata(duration_ms=0),
        )
    )
    assert {tool.name for tool in registry.expose(state)} == {"apply_map_plan"}


###############################################################################
def test_new_map_retrieval_does_not_expose_stale_evidence_tools() -> None:
    registry = _registry()
    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.DATA_RETRIEVAL,
        task_mode="execute",
        presentation="map",
        location_mode="target",
        operation="retrieve",
        capability_queries=["earthquakes"],
    )
    state.phase = AgentPhase.BUILD_TOOL_CONTEXT
    state.capability_ids = ["places:hospitals"]
    state.location_refs["japan"] = ResolvedLocation(
        label="Japan",
        latitude=35.0,
        longitude=139.0,
    )
    state.evidence_refs = ["evidence-from-an-earlier-turn"]

    exposed = {tool.name for tool in registry.expose(state)}

    assert "execute_geospatial_capability" in exposed
    assert "apply_map_plan" in exposed
    assert "inspect_evidence" not in exposed
    assert "transform_evidence" not in exposed


###############################################################################
def test_map_rendering_add_layer_does_not_expose_stale_evidence_tools() -> None:
    registry = _registry()
    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.MAP_RENDERING,
        secondary_domains=(CapabilityDomain.DATA_RETRIEVAL,),
        task_mode="execute",
        presentation="map",
        location_mode="target",
        operation="add_layer",
        capability_queries=["earthquakes"],
    )
    state.phase = AgentPhase.BUILD_TOOL_CONTEXT
    state.capability_ids = ["places:hospitals"]
    state.location_refs["japan"] = ResolvedLocation(
        label="Japan",
        latitude=35.0,
        longitude=139.0,
    )
    state.evidence_refs = ["evidence-from-an-earlier-turn"]

    exposed = {tool.name for tool in registry.expose(state)}

    assert "apply_map_plan" in exposed
    assert "inspect_evidence" not in exposed
    assert "transform_evidence" not in exposed


###############################################################################
def test_map_add_route_ignores_capability_target_for_location_prerequisite() -> None:
    registry = _registry()
    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.MAP_RENDERING,
        secondary_domains=(CapabilityDomain.DATA_RETRIEVAL,),
        task_mode="execute",
        presentation="map",
        location_mode="target",
        operation="add_layer",
        target_refs=["earthquakes", "Japan"],
        spatial_scope={
            "kind": "administrative_geometry",
            "relationship": "around",
            "target_refs": ["Japan"],
        },
        capability_queries=["earthquakes"],
    )
    state.phase = AgentPhase.BUILD_TOOL_CONTEXT
    state.capability_ids = ["traffic"]
    state.location_refs["japan"] = ResolvedLocation(
        label="Japan",
        latitude=35.0,
        longitude=139.0,
    )

    exposed = {tool.name for tool in registry.expose(state)}

    assert "execute_geospatial_capability" in exposed
    assert "resolve_geospatial_location" not in exposed


###############################################################################
def test_capability_schema_is_specialized_to_validated_shortlist() -> None:
    registry = _registry()
    state = _state()
    state.route = _route()
    state.phase = AgentPhase.BUILD_TOOL_CONTEXT
    state.capability_ids = ["places:hospitals"]
    state.location_refs["zurich"] = ResolvedLocation(
        label="Zurich",
        latitude=47.3769,
        longitude=8.5417,
    )

    definition = next(
        tool
        for tool in registry.expose(state)
        if tool.name == "execute_geospatial_capability"
    )
    capability_schema = definition.parameters_json_schema["properties"]["capability_id"]
    assert capability_schema["enum"] == ["places:hospitals"]
    assert definition.parameters_json_schema["properties"]["arguments"] == {
        "type": "object",
        "required": ["query"],
        "properties": {"query": {"type": "string", "minLength": 1}},
        "additionalProperties": False,
    }


###############################################################################
def _exposed_for_sources(
    capability_registry: CapabilityRegistry, capability_ids: list[str]
) -> dict[str, dict[str, Any]]:
    """Parameter properties of each tool offered once the place is resolved."""

    state = _state()
    state.route = _route()
    state.phase = AgentPhase.BUILD_TOOL_CONTEXT
    state.capability_ids = capability_ids
    state.location_refs["zurich"] = ResolvedLocation(
        label="Zurich", latitude=47.3769, longitude=8.5417
    )
    return {
        tool.name: tool.parameters_json_schema["properties"]
        for tool in _registry(capability_registry).expose(state)
    }


###############################################################################
@pytest.mark.parametrize(
    ("capability_ids", "descriptions"),
    [
        # One shared schema: nothing tells the sources' arguments apart.
        (["usgs_earthquakes", "emsc_earthquakes", "gdacs_disaster_events"], {}),
        (
            [
                "gbif_species_occurrences",
                "overpass_residential_buildings",
                "usgs_earthquakes",
            ],
            {
                "taxon": "Only for gbif_species_occurrences.",
                "location_text": "Not for overpass_residential_buildings.",
                "limit": (
                    'gbif_species_occurrences: {"maximum": 300, "minimum": 1, '
                    '"type": "integer"}. overpass_residential_buildings, '
                    'usgs_earthquakes: {"maximum": 10000, "minimum": 1, '
                    '"type": "integer"}.'
                ),
            },
        ),
    ],
    ids=["shared_schema", "differing_schemas"],
)
def test_shortlisted_sources_are_spelled_out_on_the_execute_tool(
    capability_ids: list[str], descriptions: dict[str, str]
) -> None:
    exposed = _exposed_for_sources(CapabilityRegistry(), capability_ids)

    assert "describe_geospatial_capability" not in exposed
    execute = exposed["execute_geospatial_capability"]
    assert execute["capability_id"]["enum"] == capability_ids
    cards = execute["capability_id"]["description"].splitlines()[1:]
    assert [card.split(":")[0] for card in cards] == [
        f"- {capability_id}" for capability_id in capability_ids
    ]
    # Only operations a shortlisted source accepts can be chosen.
    registry = CapabilityRegistry()
    assert set(execute["operation"]["enum"]) == {
        operation
        for capability_id in capability_ids
        for operation in registry.execution_contract(capability_id)[
            "supported_operations"
        ]
    }
    arguments = execute["arguments"]["properties"]
    # The route owns geography and time.
    assert not arguments.keys() & {
        "bbox",
        "latitude",
        "longitude",
        "location_ref",
        "location_refs",
        "time",
        "temporal_mode",
        "start_time_iso",
        "end_time_iso",
    }
    stated = {
        name: spec["description"]
        for name, spec in arguments.items()
        if "description" in spec
    }
    if not descriptions:
        assert stated == {}
    for name, expected in descriptions.items():
        assert stated[name].endswith(expected)


###############################################################################
@pytest.mark.parametrize(
    ("capability_ids", "spelled_out"),
    [
        (
            [item["id"] for item in CapabilityRegistry().list_capabilities()[:count]],
            count <= MAX_INLINE_SOURCES,
        )
        for count in (MAX_INLINE_SOURCES, MAX_INLINE_SOURCES + 1)
    ]
    + [(["usgs_earthquakes", "unknown_source"], False)],
    ids=["at_the_limit", "over_the_limit", "unknown_source"],
)
def test_sources_that_cannot_be_spelled_out_are_described_on_request(
    capability_ids: list[str], spelled_out: bool
) -> None:
    exposed = _exposed_for_sources(CapabilityRegistry(), capability_ids)

    assert ("describe_geospatial_capability" in exposed) is not spelled_out
    execute = exposed["execute_geospatial_capability"]
    assert execute["capability_id"]["enum"] == capability_ids
    assert (
        "describe_geospatial_capability" in execute["arguments"].get("description", "")
    ) is not spelled_out


###############################################################################
def test_map_plan_is_not_exposed_for_text_only_routes() -> None:
    registry = _registry()
    state = _state()
    state.route = _route().model_copy(update={"presentation": "text"})
    state.phase = AgentPhase.BUILD_TOOL_CONTEXT
    state.capability_ids = ["places:hospitals"]
    state.location_refs["zurich"] = ResolvedLocation(
        label="Zurich", latitude=47.3769, longitude=8.5417
    )

    assert "apply_map_plan" not in {tool.name for tool in registry.expose(state)}


###############################################################################
def test_policy_authorizes_typed_capability_calls_once_against_route_and_runtime() -> (
    None
):
    registry = _registry()
    state = _state()
    state.route = _route()
    state.phase = AgentPhase.BUILD_TOOL_CONTEXT
    state.capability_ids = ["places:hospitals"]
    tool = registry.get("execute_geospatial_capability")
    assert tool is not None
    policy = PolicyEngine(
        location_resolver=FakeResolver(),  # type: ignore[arg-type]
        capability_registry=FakeCapabilityRegistry(),  # type: ignore[arg-type]
        runtime_registry=FakeRuntimeRegistry(),  # type: ignore[arg-type]
    )

    allowed = policy.authorize(
        tool,
        ExecuteCapabilityInput(capability_id="places:hospitals"),
        state,
    )
    rejected = policy.authorize(
        tool,
        ExecuteCapabilityInput(capability_id="places:unknown"),
        state,
    )

    assert allowed.allowed is True
    assert rejected.allowed is False
    assert rejected.metadata["code"] == "capability_not_shortlisted"


###############################################################################
def test_policy_rejects_capability_execution_on_map_only_routes() -> None:
    registry = _registry()
    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.MAP_RENDERING,
        task_mode="execute",
        presentation="map",
        location_mode="target",
    )
    state.phase = AgentPhase.BUILD_TOOL_CONTEXT
    state.capability_ids = ["places:hospitals"]
    tool = registry.get("execute_geospatial_capability")
    assert tool is not None
    policy = PolicyEngine(
        location_resolver=FakeResolver(),  # type: ignore[arg-type]
        capability_registry=FakeCapabilityRegistry(),  # type: ignore[arg-type]
        runtime_registry=FakeRuntimeRegistry(),  # type: ignore[arg-type]
    )

    rejected = policy.authorize(
        tool,
        ExecuteCapabilityInput(capability_id="places:hospitals"),
        state,
    )

    assert rejected.allowed is False
    assert rejected.metadata["code"] == "route_domain_mismatch"


###############################################################################
def test_policy_allows_capability_execution_on_data_bearing_map_routes() -> None:
    registry = _registry()
    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.MAP_RENDERING,
        secondary_domains=[CapabilityDomain.DATA_RETRIEVAL],
        task_mode="execute",
        presentation="map",
        location_mode="target",
    )
    state.phase = AgentPhase.BUILD_TOOL_CONTEXT
    state.capability_ids = ["places:hospitals"]
    tool = registry.get("execute_geospatial_capability")
    assert tool is not None
    policy = PolicyEngine(
        location_resolver=FakeResolver(),  # type: ignore[arg-type]
        capability_registry=FakeCapabilityRegistry(),  # type: ignore[arg-type]
        runtime_registry=FakeRuntimeRegistry(),  # type: ignore[arg-type]
    )

    allowed = policy.authorize(
        tool,
        ExecuteCapabilityInput(capability_id="places:hospitals"),
        state,
    )

    assert allowed.allowed is True


###############################################################################
def test_coverage_rejection_offers_a_covering_source_for_the_same_phenomenon() -> None:
    # S16-T1: a US-only radar for Tokyo; the rejection names the covering
    # source (declared fallback, shortlisted, or any catalog substitute) and
    # tells the model to use it and disclose the substitution.
    def radar(
        identifier: str,
        name: str,
        coverage: str,
        hints: list[str],
        fallback_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        return {
            "id": identifier,
            "name": name,
            "executionContract": {
                "coverage": coverage,
                "render_support": "raster",
                "fallback_ids": fallback_ids or [],
            },
            "agenticUse": {"plannerHints": hints},
        }

    catalog = {
        "us_radar": radar(
            "us_radar", "US Radar", "united-states", ["radar", "precipitation"]
        ),
        "global_roads": radar("global_roads", "Global Roads", "global", ["roads"]),
        "global_radar": radar(
            "global_radar", "Global Radar", "global-partial", ["radar"]
        ),
    }
    state = _state()
    state.route = _route()
    state.location_refs = {
        "tokyo": ResolvedLocation(
            label="Tokyo, Japan", latitude=35.68, longitude=139.69, country="Japan"
        )
    }
    tool = _registry().get("execute_geospatial_capability")
    assert tool is not None

    def reject(source: dict[str, dict[str, Any]], shortlist: list[str]) -> Any:
        state.capability_ids = shortlist
        policy = PolicyEngine(
            capability_registry=SimpleNamespace(  # type: ignore[arg-type]
                get_capability=source.get,
                list_capabilities=lambda: list(source.values()),
            ),
            runtime_registry=FakeRuntimeRegistry(),  # type: ignore[arg-type]
        )
        return policy.authorize(
            tool, ExecuteCapabilityInput(capability_id="us_radar"), state
        )

    shortlisted = reject(catalog, ["us_radar", "global_roads", "global_radar"])
    # Not shortlisted: the catalog's substitute is still found.
    discovered = reject(catalog, ["us_radar", "global_roads"])
    declared_catalog = {
        **catalog,
        "us_radar": radar(
            "us_radar",
            "US Radar",
            "united-states",
            ["radar"],
            fallback_ids=["global_roads", "global_radar"],
        ),
    }
    # Declared fallbacks are tried first, and only one sharing the phenomenon qualifies.
    declared = reject(declared_catalog, ["us_radar"])
    without = reject(
        {key: catalog[key] for key in ("us_radar", "global_roads")}, ["us_radar"]
    )

    for rejected in (shortlisted, discovered, declared):
        assert rejected.allowed is False
        assert rejected.metadata["code"] == "unavailable_coverage"
        assert rejected.metadata["alternative_id"] == "global_radar"
    assert shortlisted.reason == (
        "US Radar only covers United States, so it has no data for Tokyo, Japan. "
        "Global Radar covers Tokyo, Japan for the same kind of data and is now available: "
        "use it instead, and tell the user plainly that US Radar only covers United States "
        "and Global Radar is shown in its place."
    )
    assert without.metadata["alternative_id"] == ""
    assert "No other available source covers Tokyo, Japan" in str(without.reason)


###############################################################################
def test_location_reference_never_falls_back_to_another_resolved_location() -> None:
    state = _state()
    state.location_refs = {
        "rome": ResolvedLocation(label="Rome", latitude=41.9, longitude=12.5),
        "zurich": ResolvedLocation(label="Zurich", latitude=47.3769, longitude=8.5417),
    }

    missing = ExecuteCapabilityInput(
        capability_id="places:hospitals",
        location_ref="lugano",
    )
    explicit = ExecuteCapabilityInput(
        capability_id="places:hospitals",
        location_ref="zurich",
    )

    assert _location_for_request(missing, state) is None
    assert _location_for_request(explicit, state) == state.location_refs["zurich"]
    assert (
        _location_for_request(
            ExecuteCapabilityInput(capability_id="places:hospitals"), state
        )
        is None
    )


###############################################################################
@pytest.mark.parametrize(
    ("ref", "latitude", "longitude", "mirrored"),
    [
        ("0, -140", 0.0, -140.0, "0, 140"),
        ("40, -74", 40.0, -74.0, "40, 74"),
        ("-33, 151", -33.0, 151.0, "33, 151"),
    ],
)
def test_coordinate_reference_keeps_its_minus_sign(
    ref: str, latitude: float, longitude: float, mirrored: str
) -> None:
    state = _state()
    location = ResolvedLocation(label=ref, latitude=latitude, longitude=longitude)
    state.location_refs = {ref: location}
    state.goal = AgentGoal(
        goal="Earthquakes near this point",
        task_mode="execute",
        presentation="map",
        operation="inspect",
        location_mode="target",
        target_ids=[f"latitude {latitude:g}, longitude {longitude:g}"],
    )

    def errors(location_ref: str) -> list[str]:
        request = ExecuteCapabilityInput(
            capability_id="places:hospitals", location_ref=location_ref
        )
        return [
            error
            for error in _capability_semantic_validator(request, state)
            if "exact" in error and "location" in error
        ]

    def located(location_ref: str) -> ResolvedLocation | None:
        return _location_for_request(
            ExecuteCapabilityInput(
                capability_id="places:hospitals", location_ref=location_ref
            ),
            state,
        )

    assert located(ref) == location
    assert errors(ref) == []
    assert located(mirrored) is None
    assert errors(mirrored)


###############################################################################
def test_location_reference_also_matches_the_resolved_label() -> None:
    state = _state()
    state.location_refs = {
        "zurich": ResolvedLocation(
            label="Zurich, Switzerland", latitude=47.3769, longitude=8.5417
        ),
        "lisbon": ResolvedLocation(
            label="Lisbon, Portugal", latitude=38.7078, longitude=-9.1366
        ),
    }

    by_label = ExecuteCapabilityInput(
        capability_id="places:hospitals",
        location_ref="Lisbon, Portugal",
    )

    assert _location_for_request(by_label, state) == state.location_refs["lisbon"]

    # A follow-up goal names its targets by label; the resolved key of the
    # same place is the same target, while an unrelated place stays rejected.
    state.goal = AgentGoal(
        goal="Add radar to this map",
        task_mode="execute",
        presentation="map",
        operation="add_layer",
        location_mode="target",
        target_ids=["Zurich, Switzerland", "Lisbon, Portugal"],
    )
    by_key = ExecuteCapabilityInput(
        capability_id="places:hospitals", location_ref="lisbon"
    )
    elsewhere = ExecuteCapabilityInput(
        capability_id="places:hospitals", location_ref="rome"
    )

    assert _location_for_request(by_key, state) == state.location_refs["lisbon"]
    assert not any(
        "exact target" in error
        for error in _capability_semantic_validator(by_key, state)
    )
    assert _location_for_request(elsewhere, state) is None
    assert any(
        "exact target" in error
        for error in _capability_semantic_validator(elsewhere, state)
    )


###############################################################################
class _FakeProviderLayerService:
    # -------------------------------------------------------------------------
    def __init__(self) -> None:
        self.limit: int | None = None

    # -------------------------------------------------------------------------
    async def list_provider_layers(
        self, provider_id: str, **kwargs: Any
    ) -> GeospatialProviderLayersResponse:
        self.limit = int(kwargs["limit"])
        return GeospatialProviderLayersResponse(
            provider=provider_id,
            layers=[
                GeospatialProviderLayerDescriptor(
                    provider=provider_id,
                    layer_id=f"layer-{index}",
                    title=f"Layer {index}",
                    rendering_mode="raster",
                    source_protocol="wms",
                    data_format="image/png",
                    geometry_type="raster",
                )
                for index in range(3)
            ],
        )


###############################################################################
class _FakeEvidenceStore:
    # -------------------------------------------------------------------------
    def __init__(self) -> None:
        self.payload: Any = None

    # -------------------------------------------------------------------------
    def create(self, **kwargs: Any) -> Any:
        self.payload = kwargs
        return type("Evidence", (), {"evidence_id": "evidence-provider-layers"})()


###############################################################################
def test_provider_layer_discovery_is_only_exposed_for_provider_route() -> None:
    registry = _registry()
    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.PROVIDER_DISCOVERY,
        task_mode="execute",
        presentation="text",
        location_mode="none",
        capability_queries=["obscure layer"],
    )
    state.phase = AgentPhase.BUILD_TOOL_CONTEXT

    assert {tool.name for tool in registry.expose(state)} == {
        "discover_geospatial_capabilities",
        "discover_geospatial_provider_layers",
    }

    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.DATA_RETRIEVAL,
        task_mode="execute",
        presentation="text",
        location_mode="none",
        capability_queries=["obscure layer"],
    )
    assert "discover_geospatial_provider_layers" not in {
        tool.name for tool in registry.expose(state)
    }


###############################################################################
@pytest.mark.asyncio
async def test_provider_layer_discovery_uses_bounded_pagination_and_evidence() -> None:
    provider_service = _FakeProviderLayerService()
    evidence_store = _FakeEvidenceStore()
    handler = ProviderLayerToolHandler(
        geospatial_api_service=provider_service,  # type: ignore[arg-type]
        evidence_repository=evidence_store,  # type: ignore[arg-type]
    )
    state = _state()
    state.run_id = "run-1"

    result = await handler.discover(
        ProviderLayerDiscoveryInput(
            provider_id="gibs",
            cursor="1",
            limit=1,
        ),
        state,
    )

    assert result.status == "success"
    assert result.data["layers"][0]["layer_id"] == "layer-1"  # type: ignore[index]
    assert result.data["next_cursor"] == "2"  # type: ignore[index]
    assert result.evidence_refs == ["evidence-provider-layers"]
    assert state.evidence_refs == ["evidence-provider-layers"]
    assert (
        provider_service.limit == 251
    )  # one past the ceiling shows whether the catalog was cut
    assert evidence_store.payload["run_id"] == "run-1"


###############################################################################
def test_tool_inputs_normalize_unambiguous_model_spellings() -> None:
    execute = ExecuteCapabilityToolInput.model_validate(
        {
            "capability_id": "openmeteo_weather_forecast",
            "temporal_mode": "current",
            "bbox": "[5.9, 45.8, 10.5, 47.8]",
            "arguments": {"location_ref": "lugano"},
        }
    )
    inspect = InspectEvidenceInput.model_validate(
        {"evidence_ref": "evidence-1", "view": "records"}
    )

    assert execute.location_ref == "lugano" and execute.arguments == {}
    assert inspect.view == "page"


###############################################################################
@pytest.mark.parametrize(
    "location_type,expected", [("country", "bbox"), ("city", None)]
)
def test_unscoped_country_target_is_queried_as_its_area(
    location_type: str, expected: str | None
) -> None:
    location = ResolvedLocation(
        label="Japan",
        latitude=36.2,
        longitude=138.25,
        bbox=[122.9, 20.2, 154.2, 45.7],
        location_type=location_type,
    )
    extent = _lower_execution_extent({}, location, radius_m=None)

    assert (extent.kind if extent is not None and extent.bbox else None) == expected


###############################################################################
def test_inspecting_evidence_can_rank_records_without_a_derived_dataset() -> None:
    from server.services.agent.tool_handlers.evidence import _inspect_payload

    payload = {
        "features": [
            {"properties": {"place": name, "mag": mag}}
            for name, mag in (("a", 4.1), ("b", 6.1), ("c", 5.2))
        ]
    }
    top = _inspect_payload(
        payload, view="page", fields=["place"], cursor=None, limit=2, sort_by="mag"
    )
    assert [item["place"] for item in top["records"]] == ["b", "c"]


###############################################################################
def test_resolved_reference_matches_a_goal_target_spelled_differently() -> None:
    state = _state()
    state.goal = AgentGoal(
        goal="Show fires",
        task_mode="execute",
        presentation="map",
        operation="show",
        location_mode="target",
        target_ids=["San Mauro Torinese, Turin, Piedmont, Italy"],
    )
    state.location_refs["san mauro torinese, piedmont, italy"] = ResolvedLocation(
        label="San Mauro Torinese, Turin, Piedmont, 10099, Italy",
        latitude=45.1,
        longitude=7.76,
    )

    errors = _capability_semantic_validator(
        ExecuteCapabilityInput(
            capability_id="places:hospitals",
            location_ref="san mauro torinese, piedmont, italy",
        ),
        state,
    )

    assert not any("location_ref" in item for item in errors)


###############################################################################
def test_ranking_named_places_needs_each_places_value_not_derived_records() -> None:
    from server.services.agent.tool_registry import analysis_complete

    # Live 2026-12-12: "Compare Milan and Turin for rooftop solar" ended with
    # "no result locations were derived", and the Turin retry of the source
    # that had answered for Milan was refused as a repeat.
    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.DATA_RETRIEVAL,
        task_mode="execute",
        presentation="text",
        location_mode="target",
        capability_queries=["solar PV yield"],
        target_refs=["Milan", "Turin"],
        analysis=AgentAnalysisIntent(kind="rank", metric="PV yield", top_k=2),
    )
    state.capability_ids = ["pvgis_solar", "SRTM_Color_Index"]
    state.location_refs = {
        "milan": ResolvedLocation(label="Milan, Italy", latitude=45.46, longitude=9.19),
        "turin": ResolvedLocation(label="Turin, Italy", latitude=45.07, longitude=7.68),
    }

    def executed(capability_id: str, location_ref: str, result_type: str) -> ToolResult:
        return ToolResult(
            call_id=f"{capability_id}-{location_ref}",
            tool_name="execute_geospatial_capability",
            status="success",
            summary="ok",
            data={"query": {"location_ref": location_ref}},
            metadata=ToolExecutionMetadata(
                duration_ms=0, capability_id=capability_id, result_type=result_type
            ),
        )

    state.tool_results.extend(
        [
            executed("pvgis_solar", "milan", "metadata"),
            executed("SRTM_Color_Index", "turin", "raster"),
        ]
    )
    assert not analysis_complete(state)
    assert (
        _capability_semantic_validator(
            ExecuteCapabilityInput(capability_id="pvgis_solar", location_ref="turin"),
            state,
        )
        == []
    )
    assert _capability_semantic_validator(
        ExecuteCapabilityInput(capability_id="pvgis_solar", location_ref="milan"),
        state,
    )

    state.tool_results.append(executed("pvgis_solar", "turin", "metadata"))
    assert analysis_complete(state)

    # A source with many records per place still ranks records.
    for result in state.tool_results:
        result.data = {**(result.data or {}), "feature_count": 40}
    assert not analysis_complete(state)


###############################################################################
def test_a_collection_source_searches_around_a_small_place_or_bare_point() -> None:
    bridge = ResolvedLocation(
        label="Tower Bridge",
        latitude=51.5055,
        longitude=-0.0754,
        source="test",
        bbox=[-0.0764, 51.5045, -0.0744, 51.5065],
    )
    for location, spatial in (
        (bridge, {"kind": "radius"}),
        (bridge, {"kind": "point"}),
        (bridge.model_copy(update={"bbox": None}), {}),
    ):
        extent = _lower_execution_extent(
            spatial, location, radius_m=None, point_scope=False
        )
        assert extent is not None and extent.bbox is not None
        west, south, east, north = extent.bbox
        assert 0.08 < north - south < 0.1
        assert west < location.longitude < east


###############################################################################
def test_only_credential_fields_are_redacted() -> None:
    assert safe_request_params(
        {"api_key": "a", "key": "b", "X-Api-Key": "c", "taxonKey": 212, "joinKey": "d"}
    ) == {
        "X-Api-Key": "<redacted>",
        "api_key": "<redacted>",
        "joinKey": "d",
        "key": "<redacted>",
        "taxonKey": 212,
    }

from __future__ import annotations

import json
from collections import deque
from typing import Any

import pytest

from server.domain.agent.capability_domains import CapabilityDomain
from server.domain.agent.capability_route import (
    AgentPhase,
    AgentRunState,
    CapabilityRoute,
)
from server.domain.agent.decision import ResolvedLocation
from server.domain.agent.evidence import AgentEvidenceSummary
from server.domain.agent.reliability import AgentExecutionBudget
from server.domain.agent.tool_result import (
    ToolExecutionError,
    ToolExecutionMetadata,
    ToolResult,
)
from server.domain.geospatial.providers import ProviderResponse
from server.domain.llm.types import LLMResult, LLMToolCall
from server.contracts.geospatial import (
    MapSession,
    OverlayCollectionState,
    ViewportPolicy,
)
from server.services.llm.errors import LLMProviderRequestError
from server.services.agent.agent_loop import AgentLoop
from server.services.agent.run_obligations import (
    compile_native_goal,
    pending_native_requirements,
)
from server.services.agent.run_context import AgentLoopRequest
from server.services.agent.capability_router import CapabilityRouter
from server.services.agent.completion import describe_requirements
from server.services.agent.native_tools import register_agent_tools
from server.services.agent.policy_engine import PolicyEngine
from server.services.agent.tool_executor import ToolExecutor
from server.services.agent.tool_registry import ToolRegistry
from server.services.geospatial.capability_registry import CapabilityRegistry
from server.services.geospatial.runtime_registry import RuntimeRegistry

MAP_STATE_ROUTE = {
    "primary_domain": "map_state",
    "task_mode": "execute",
    "presentation": "map",
    "operation": "restyle",
    "target_refs": ["earthquakes"],
}
DATA_ROUTE = {
    "primary_domain": "data_retrieval",
    "task_mode": "execute",
    "presentation": "map",
    "location_mode": "search_area",
    "target_refs": ["World"],
    "operation": "show",
    "capability_queries": ["earthquake"],
    "explicit_capability_ids": ["usgs_earthquakes"],
    "analysis": {"kind": "threshold", "metric": "magnitude"},
}
FILTER = {
    "evidence_refs": ["evidence-1"],
    "operations": [
        {"op": "attribute_filter", "field": "magnitude", "operator": "gte", "value": 5}
    ],
}


###############################################################################
class _Model:
    # -------------------------------------------------------------------------
    def __init__(self, results: list[LLMResult | Exception]) -> None:
        self._results = deque(results)
        self.requests: list[Any] = []

    # -------------------------------------------------------------------------
    def get_provider(self, provider: str) -> "_Model":
        del provider
        return self

    # -------------------------------------------------------------------------
    async def achat(self, request: Any, **kwargs: Any) -> LLMResult:
        del kwargs
        self.requests.append(request)
        item = self._results.popleft()
        if isinstance(item, Exception):
            raise item
        return item


###############################################################################
def _call(call_id: str, name: str, arguments: dict[str, Any]) -> LLMResult:
    return LLMResult(
        content="", tool_calls=[LLMToolCall(id=call_id, name=name, arguments=arguments)]
    )


###############################################################################
class _Evidence:
    # -------------------------------------------------------------------------
    def __init__(self) -> None:
        self.records: dict[str, tuple[AgentEvidenceSummary, bytes]] = {}

    # -------------------------------------------------------------------------
    def create(self, **kwargs: Any) -> AgentEvidenceSummary:
        ref = f"evidence-{len(self.records) + 1}"
        raw = json.dumps(kwargs["payload"]).encode()
        summary = AgentEvidenceSummary(
            evidence_id=ref,
            kind=kwargs["kind"],
            media_type=kwargs["media_type"],
            status=kwargs["status"],
            summary=kwargs["summary"],
            provenance=kwargs["provenance"],
            byte_size=len(raw),
            map_eligibility="renderable",
        )
        self.records[ref] = summary, raw
        return summary

    # -------------------------------------------------------------------------
    def get_payload(
        self, ref: str, **kwargs: Any
    ) -> tuple[AgentEvidenceSummary, bytes] | None:
        return self.records.get(ref)

    # -------------------------------------------------------------------------
    def get_summary(self, ref: str, **kwargs: Any) -> AgentEvidenceSummary | None:
        record = self.records.get(ref)
        return record[0] if record else None


###############################################################################
class _Quakes:
    # -------------------------------------------------------------------------
    async def fetch(self, provider: str, request: Any) -> ProviderResponse:
        return ProviderResponse(
            capability_id=request.capability_id,
            provider_id=provider,
            payload={
                "features": [
                    {"latitude": 10.0, "longitude": 20.0, "magnitude": 6.1},
                    {"latitude": 11.0, "longitude": 21.0, "magnitude": 2.3},
                ],
                "value_kind": "observation",
            },
            result_type="features",
            units={"magnitude": "M"},
            coverage={
                "bbox": [-180, -90, 180, 90],
                "type": "grid_sample",
                "spatial_scope_satisfied": True,
                "temporal_scope_satisfied": True,
            },
        )


###############################################################################
def _loop(model: _Model, evidence: _Evidence) -> AgentLoop:
    capabilities = CapabilityRegistry()
    runtime = RuntimeRegistry(
        catalog_snapshot=capabilities.catalog_snapshot, credentials_repo=None
    )
    registry = ToolRegistry(runtime_registry=runtime)
    register_agent_tools(
        registry,
        capability_registry=capabilities,
        runtime_registry=runtime,
        provider_registry=_Quakes(),
        evidence_repository=evidence,  # type: ignore[arg-type]
        geospatial_api_service=object(),
        location_resolver=object(),
    )  # type: ignore[arg-type]
    return AgentLoop(
        provider_factory=model,  # type: ignore[arg-type]
        capability_router=CapabilityRouter(
            capability_registry=capabilities, runtime_registry=runtime
        ),
        tool_registry=registry,
        tool_executor=ToolExecutor(
            tool_registry=registry,
            policy_engine=PolicyEngine(
                capability_registry=capabilities, runtime_registry=runtime
            ),
        ),
    )


###############################################################################
def _follow_up_state() -> tuple[AgentRunState, ToolResult, _Evidence]:
    """A run that follows an earthquake map: the map is active and evidence exists."""

    evidence = _Evidence()
    evidence.create(
        kind="vector",
        media_type="application/json",
        status="available",
        payload={
            "features": [
                {"latitude": 10.0, "longitude": 20.0, "magnitude": 6.1},
                {"latitude": 11.0, "longitude": 21.0, "magnitude": 2.3},
            ]
        },
        summary={},
        provenance={"capability_id": "usgs_earthquakes", "units": {"magnitude": "M"}},
    )

    prior = ToolResult(
        call_id="prior-execute",
        tool_name="execute_geospatial_capability",
        status="success",
        summary="21 events",
        data={"kind": "features", "query": {}},
        evidence_refs=["evidence-1"],
        metadata=ToolExecutionMetadata(
            duration_ms=0, capability_id="usgs_earthquakes", result_type="features"
        ),
    )
    state = AgentRunState(
        phase=AgentPhase.RECEIVE_REQUEST,
        request_id="beam",
        conversation_id="beam",
        user_message="Only keep those above magnitude 5",
        evidence_refs=["evidence-1"],
        tool_results=[prior],
        active_map_session=MapSession(
            session_id="map-1",
            resolved_location=ResolvedLocation(label="World", latitude=0, longitude=0),
            basemap_id="osm_default",
            viewport=ViewportPolicy(center_latitude=0, center_longitude=0),
            basemap={"id": "osm_default", "label": "OpenStreetMap"},
            overlay_collection=OverlayCollectionState(revision=1),
        ),
    )
    return state, prior, evidence


###############################################################################
async def _run(model: _Model, state: AgentRunState, evidence: _Evidence) -> Any:
    return await _loop(model, evidence).run(
        AgentLoopRequest(
            provider="scripted",
            model="scripted",
            state=state,
            budget=AgentExecutionBudget(total_seconds=15, hard_max_seconds=15),
            max_no_progress_corrections=0,
        )
    )


###############################################################################
def _unrenderable_discovery(constraint: str) -> ToolResult:
    return ToolResult(
        call_id="discover-1",
        tool_name="discover_geospatial_capabilities",
        status="valid_empty",
        summary="No enabled capability satisfies the map rendering.",
        data={
            "capabilities": [],
            "diagnostics": {
                "unmet_constraints": [
                    {"constraint": constraint, "alternatives": [{"id": "pvgis_solar"}]}
                ]
            },
        },
        metadata=ToolExecutionMetadata(duration_ms=0),
    )


###############################################################################
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("presentation", "constraint", "downgraded"),
    [
        ("both", "map_rendering", True),
        ("both", "operation", False),
        ("map", "map_rendering", False),
    ],
)
async def test_both_route_drops_to_text_when_only_non_rendering_sources_match(
    presentation: str, constraint: str, downgraded: bool
) -> None:
    loop = _loop(_Model([]), _Evidence())
    state = AgentRunState(
        phase=AgentPhase.MODEL_STEP,
        request_id="solar",
        conversation_id="solar",
        user_message="How much solar energy could a rooftop panel produce in Seville?",
    )
    route = CapabilityRoute.model_validate(
        {
            "primary_domain": "data_retrieval",
            "task_mode": "execute",
            "presentation": presentation,
            "location_mode": "target",
            "target_refs": ["Seville"],
            "operation": "inspect",
            "capability_queries": ["solar irradiance"],
        }
    )
    state.route = route
    compile_native_goal(state, route, requests_entities=False, servable_queries=list)  # type: ignore[arg-type]
    request = AgentLoopRequest(
        provider="scripted",
        model="scripted",
        state=state,
        budget=AgentExecutionBudget(total_seconds=15, hard_max_seconds=15),
    )

    changed = await loop.route_control.downgrade_unrenderable_route(
        request, route, [_unrenderable_discovery(constraint)]
    )

    assert changed is downgraded
    assert state.route is not None
    assert state.route.presentation == ("text" if downgraded else presentation)
    assert ("map_candidate_prepared" in state.completion_requirements) is (
        not downgraded
    )
    assert ("pvgis_solar" in state.capability_ids) is downgraded


###############################################################################
@pytest.mark.asyncio
async def test_filter_misrouted_as_restyle_is_revised_once_and_keeps_evidence() -> None:
    state, prior, evidence = _follow_up_state()
    model = _Model(
        [
            _call("route-1", "route_request", MAP_STATE_ROUTE),
            _call("filter-1", "transform_evidence", FILTER),
            _call("route-2", "route_request", DATA_ROUTE),
            _call("filter-2", "transform_evidence", FILTER),
            LLMResult(content="Only the magnitude 6.1 event matches."),
        ]
    )
    result = await _run(model, state, evidence)

    assert len(state.route_revisions) == 1
    revision = state.route_revisions[0]
    assert revision["outcome"] == "revised"
    assert revision["reason"] == "transform_evidence_unavailable_for_map_state_route"
    assert revision["previous_route"]["primary_domain"] == "map_state"  # type: ignore[index]
    assert (
        state.route is not None
        and state.route.primary_domain is CapabilityDomain.DATA_RETRIEVAL
    )
    assert state.goal is not None and state.goal.operation == "show"
    # Completed evidence survives the revision and feeds the corrected filter.
    assert state.tool_results[0] is prior
    assert [
        r.status for r in state.tool_results if r.tool_name == "transform_evidence"
    ] == ["failed", "success"], [r.error for r in state.tool_results]
    # The data-filter route owns the request now; the map is still to be redone.
    assert result.stopped_reason != "goal_satisfied"


###############################################################################
@pytest.mark.asyncio
async def test_unfixable_filter_ends_unmet_and_revises_only_once() -> None:
    state, _, evidence = _follow_up_state()
    model = _Model(
        [
            _call("route-1", "route_request", MAP_STATE_ROUTE),
            _call("filter-1", "transform_evidence", FILTER),
            # The revised route is still a restyle, so the filter stays inexpressible.
            _call("route-2", "route_request", MAP_STATE_ROUTE),
            _call("filter-2", "transform_evidence", FILTER),
            LLMResult(content="I applied the magnitude filter to the map."),
        ]
    )
    result = await _run(model, state, evidence)

    assert len(state.route_revisions) == 1
    assert state.route_revisions[0]["outcome"] == "revised"
    assert result.stopped_reason != "goal_satisfied"
    assert state.prepared_map_session is None
    assert "could not be applied" in result.final_text
    assert "requested_transform_applied" in pending_native_requirements(state)  # pyright: ignore[reportPrivateUsage]
    assert "filter or data operation" in describe_requirements(
        ["requested_transform_applied"]
    )


###############################################################################
def _revision_messages(model: _Model) -> list[dict[str, Any]]:
    request = next(
        item
        for item in model.requests
        if any(
            "route_revision" in str(message.get("content")) for message in item.messages
        )
    )
    return [dict(message) for message in request.messages]


###############################################################################
@pytest.mark.asyncio
async def test_revision_request_is_a_well_formed_chat_completion_history() -> None:
    state, _, evidence = _follow_up_state()
    model = _Model(
        [
            _call("route-1", "route_request", MAP_STATE_ROUTE),
            _call("filter-1", "transform_evidence", FILTER),
            _call("route-2", "route_request", DATA_ROUTE),
            LLMResult(content="done"),
        ]
    )
    await _run(model, state, evidence)

    messages = _revision_messages(model)
    # No tool-call history: the call exposes only route_request, and the
    # failed batch has no matching tool results yet (a 400 on OpenAI-style APIs).
    assert not [m for m in messages if m.get("role") == "tool" or m.get("tool_calls")]
    assert {m["role"] for m in messages} <= {"system", "user", "assistant"}
    assert (
        messages[-1]["role"] == "user" and "route_revision" in messages[-1]["content"]
    )


###############################################################################
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("provider rejected the request"),
        LLMProviderRequestError(
            provider="scripted",
            model="scripted",
            stage="route_request",
            code="provider_bad_request",
            http_status=400,
        ),
    ],
)
async def test_failed_revision_call_keeps_the_original_route_and_records_why(
    error: Exception,
) -> None:
    state, _, evidence = _follow_up_state()
    model = _Model(
        [
            _call("route-1", "route_request", MAP_STATE_ROUTE),
            _call("filter-1", "transform_evidence", FILTER),
            error,
            LLMResult(content="I applied the magnitude filter to the map."),
        ]
    )
    result = await _run(model, state, evidence)

    assert [r["outcome"] for r in state.route_revisions] == ["failed"]
    assert state.route_revisions[0]["failure_reason"]
    assert (
        state.route is not None
        and state.route.primary_domain is CapabilityDomain.MAP_STATE
    )
    assert result.stopped_reason not in {"failed", "goal_satisfied"}
    assert "could not be applied" in result.final_text


###############################################################################
def test_route_revision_does_not_charge_the_revised_route_for_old_route_rejections() -> (
    None
):
    state, _, evidence = _follow_up_state()
    loop = _loop(_Model([]), evidence)
    call = LLMToolCall(id="filter-1", name="transform_evidence", arguments=FILTER)
    rejected = ToolResult(
        call_id="filter-1",
        tool_name="transform_evidence",
        status="failed",
        summary="not exposed",
        error=ToolExecutionError(
            error_type="tool_not_exposed",
            code="tool_not_exposed",
            message="not exposed",
            retryable=False,
            recovery="choose_alternate_tool",
        ),
        metadata=ToolExecutionMetadata(duration_ms=0),
    )
    fingerprint = loop.tool_registry.fingerprint(call)
    state.failed_fingerprints = {fingerprint: 1}
    state.validation_corrections = 1
    state.consecutive_tool_failures = 1

    loop.route_control._forgive_route_rejections(state, [call], [rejected])  # pyright: ignore[reportPrivateUsage]

    assert state.validation_corrections == 0
    assert state.consecutive_tool_failures == 0
    assert fingerprint not in state.failed_fingerprints


###############################################################################
COMPARE = "Compare today's temperatures in Lugano and Milan, then show the difference on the map"


###############################################################################
def _compare_route(
    presentation: str, targets: tuple[str, ...] = ("Lugano", "Milan")
) -> dict[str, Any]:
    """The comparison route; the model declares every explicit part of the request."""

    return {
        "primary_domain": "data_retrieval",
        "task_mode": "execute",
        "presentation": presentation,
        "location_mode": "target",
        "target_refs": list(targets),
        "operation": "compare",
        "capability_queries": ["current temperature"],
        "temporal_scope": {"mode": "current"},
        "obligations": [
            *({"kind": "location", "target_refs": [city]} for city in targets),
            *(
                {"kind": "data", "target_refs": [city], "variable": "temperature"}
                for city in targets
            ),
            {
                "kind": "analysis",
                "target_refs": list(targets),
                "variable": "temperature difference",
            },
            {"kind": "presentation", "target_refs": list(targets)},
        ],
    }


###############################################################################
def _compare_state() -> AgentRunState:
    return AgentRunState(
        phase=AgentPhase.RECEIVE_REQUEST,
        request_id="cmp",
        conversation_id="cmp",
        user_message=COMPARE,
    )


###############################################################################
def _obligation_targets(state: AgentRunState, kind: str) -> list[list[str]]:
    assert state.goal is not None
    return [item.target_ids for item in state.goal.obligations if item.kind == kind]


###############################################################################
@pytest.mark.asyncio
async def test_compound_request_dropping_the_map_is_revised_before_any_tool_runs() -> (
    None
):
    state = _compare_state()
    model = _Model(
        [
            # The first route answers in text only: the map half of the request is lost.
            _call("route-1", "route_request", _compare_route("text")),
            _call("route-2", "route_request", _compare_route("both")),
            *(LLMResult(content="Lugano is 2 °C warmer than Milan.") for _ in range(3)),
        ]
    )
    await _run(model, state, _Evidence())

    revision = state.route_revisions[0]
    assert revision["reason"] == "compound_obligation_dropped"
    assert revision["outcome"] == "revised"
    assert revision["missing_obligations"] == ["presentation:lugano:milan"]
    # The revision is the second model call: verification precedes tool execution.
    assert "missing_obligations" in str(model.requests[1].messages[-1]["content"])
    assert state.route is not None and state.route.presentation == "both"
    assert _obligation_targets(state, "location") == [["Lugano"], ["Milan"]]
    assert _obligation_targets(state, "data") == [["Lugano"], ["Milan"]]
    assert len(_obligation_targets(state, "analysis")) == 1
    assert _obligation_targets(state, "presentation") == [["Lugano", "Milan"]]
    # Tasks are seeded from the same obligations the coverage checks read.
    assert state.goal is not None
    seeded = {
        task.obligation_id
        for task in state.typed_task_state().tasks
        if task.obligation_id
    }
    assert seeded == {item.id for item in state.goal.obligations}


###############################################################################
@pytest.mark.asyncio
async def test_revision_that_drops_a_target_is_rejected_and_the_prior_route_stays() -> (
    None
):
    state = _compare_state()
    model = _Model(
        [
            _call("route-1", "route_request", _compare_route("text")),
            # The "repair" adds the map but silently forgets Milan.
            _call(
                "route-2", "route_request", _compare_route("both", targets=("Lugano",))
            ),
            *(LLMResult(content="Lugano is 2 °C warmer than Milan.") for _ in range(3)),
        ]
    )
    await _run(model, state, _Evidence())

    revision = state.route_revisions[0]
    assert revision["outcome"] == "rejected"
    dropped = revision["dropped_obligations"]
    assert isinstance(dropped, list) and "location:milan" in dropped
    assert state.route is not None and state.route.target_refs == ["Lugano", "Milan"]
    assert ["Milan"] in _obligation_targets(state, "data")


###############################################################################
@pytest.mark.asyncio
async def test_single_intent_request_is_not_revised() -> None:
    state = AgentRunState(
        phase=AgentPhase.RECEIVE_REQUEST,
        request_id="one",
        conversation_id="one",
        user_message="What is the temperature in Milan right now?",
    )
    model = _Model(
        [
            _call(
                "route-1",
                "route_request",
                {
                    "primary_domain": "data_retrieval",
                    "task_mode": "execute",
                    "presentation": "text",
                    "location_mode": "target",
                    "target_refs": ["Milan"],
                    "operation": "inspect",
                    "capability_queries": ["current temperature"],
                    "temporal_scope": {"mode": "current"},
                },
            ),
            *(LLMResult(content="It is 18 °C in Milan.") for _ in range(3)),
        ]
    )
    await _run(model, state, _Evidence())

    assert state.route_revisions == []
    assert not any(
        "route_revision" in str(m.get("content"))
        for r in model.requests
        for m in r.messages
    )
    assert state.goal is not None
    assert [(item.kind, item.target_ids) for item in state.goal.obligations] == [
        ("location", ["Milan"]),
        ("data", ["Milan"]),
    ]


###############################################################################
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "domains",
    [
        ("data_retrieval", ["place_search", "map_rendering"]),
        ("place_search", ["data_retrieval", "map_rendering"]),
        # The retired label, as a model without schema enforcement may send it.
        ("mixed", []),
        ("mixed", ["map_rendering", "place_search"]),
    ],
)
async def test_request_for_several_kinds_of_data_is_offered_the_data_tool(
    domains: tuple[str, list[str]],
) -> None:
    state = AgentRunState(
        phase=AgentPhase.RECEIVE_REQUEST,
        request_id="several",
        conversation_id="several",
        user_message="Show restaurants and the current weather in Zurich",
        location_refs={
            "Zurich": ResolvedLocation(latitude=47.37, longitude=8.54, label="Zurich")
        },
    )
    route = {
        "primary_domain": domains[0],
        "secondary_domains": domains[1],
        "task_mode": "execute",
        "presentation": "map",
        "location_mode": "target",
        "target_refs": ["Zurich"],
        "operation": "show",
        "capability_queries": ["restaurants", "current weather"],
        "obligations": [
            {"kind": "data", "target_refs": ["Zurich"], "variable": "restaurants"},
            {"kind": "data", "target_refs": ["Zurich"], "variable": "weather"},
            {"kind": "presentation", "target_refs": ["Zurich"]},
        ],
    }
    model = _Model(
        [
            _call("route-1", "route_request", route),
            *(LLMResult(content="Done.") for _ in range(12)),
        ]
    )
    await _run(model, state, _Evidence())

    assert state.route_revisions == []
    assert "required_data_retrieved" in state.completion_requirements
    assert "execute_geospatial_capability" in {
        tool.name for tool in model.requests[1].tools
    }

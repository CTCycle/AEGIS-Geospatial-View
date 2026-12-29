from __future__ import annotations

import asyncio
from collections import deque
from dataclasses import replace
import json
import logging
from typing import Any

import pytest
from pydantic import BaseModel

from server.contracts.geospatial import (
    MapSession,
    OverlayCollectionState,
    ViewportPolicy,
)
from server.domain.agent.evidence import AgentEvidenceSummary
from server.domain.agent.capability_domains import CapabilityDomain
from server.domain.agent.capability_route import (
    AgentAnalysisIntent,
    AgentGoal,
    AgentPhase,
    AgentRunState,
    AgentTemporalScope,
    CapabilityRoute,
    CompletionContract,
    RenderObservation,
    RequestObligation,
)
from server.domain.agent.decision import ResolvedLocation
from server.domain.agent.reliability import AgentExecutionBudget
from server.domain.agent.tool_result import (
    ModelObservation,
    ToolExecutionError,
    ToolExecutionMetadata,
    ToolResult,
)
from server.domain.agent.tools import RegisteredTool
from server.domain.llm.types import LLMResult, LLMToolCall, LLMToolDefinition
from server.services.agent.agent_loop import AgentLoop
from server.services.agent.server_recovery import (
    location_only_map_recovery_ref,
    needs_location_only_map_recovery,
    route_target_calls,
)
from server.services.agent.route_control import (
    RouteControl,
    budget_profile,
    keep_data_obligation,
)
from server.services.agent.model_messages import (
    assistant_and_tool_messages,
    model_context_messages,
    tool_result_messages,
    working_state_message,
)
from server.services.agent.stop_policy import (
    empty_result_note,
    evaluate_stop,
    evaluate_text_stop,
    provider_failure_clause,
    provider_failure_subject,
    render_retry_blocked,
)
from server.services.agent.answer_text import (
    discovery_findings,
    evidence_findings,
    limitation_disclosure,
    with_disclosure,
    with_findings,
)
from server.services.agent.run_obligations import (
    compile_native_goal,
    completion_checks,
    completion_summary,
    pending_catalog_discovery_cursor,
    pending_native_requirements,
)
from server.services.agent.run_context import (
    AgentLoopOutcome,
    AgentLoopRequest,
    grant_recovery_budget,
)
from server.services.agent.capability_router import CapabilityRouter
from server.services.agent.completion import (
    _value_numbers,  # pyright: ignore[reportPrivateUsage]
    data_verified_empty,
)
from server.services.agent.tool_definitions import (
    RouteRequestInput,
    TransformEvidenceInput,
)
from server.services.agent.tool_executor import ToolExecutor
from server.services.agent.tool_handlers.evidence import EvidenceToolHandler
from server.services.agent.tool_registry import ToolRegistry
from server.services.agent.vision_policy import TERMINAL_CALL_KIND
from server.services.geospatial.render_capture import RenderCaptureStore
from server.services.llm.errors import LLMProviderRequestError
from server.services.llm.transport import LLMTransportPolicy


###############################################################################
@pytest.mark.asyncio
async def test_catalog_pages_continue_without_additional_model_calls() -> None:
    from server.services.agent.tool_definitions import CapabilityDiscoveryInput

    provider = FakeProvider([LLMResult(content="117 sources are available.")])
    loop = _loop(provider)

    async def page(arguments, state):
        cursor = int(arguments.cursor)
        end = min(cursor + 12, 117)
        return ToolResult(
            call_id="page",
            tool_name="discover_geospatial_capabilities",
            status="success",
            summary="Inventory page.",
            data={
                "capabilities": [{"id": f"source-{i}"} for i in range(cursor, end)],
                "total": 117,
                "next_cursor": str(end) if end < 117 else None,
            },
            metadata=ToolExecutionMetadata(duration_ms=0),
        )

    loop.tool_registry.register(
        RegisteredTool(
            definition=LLMToolDefinition(
                name="discover_geospatial_capabilities",
                description="Inventory",
                parameters_json_schema=CapabilityDiscoveryInput.model_json_schema(),
            ),
            input_model=CapabilityDiscoveryInput,
            handler=page,
            domains=frozenset(),
            phases=frozenset({AgentPhase.BUILD_TOOL_CONTEXT}),
            visibility="model",
            prerequisites=frozenset({"route"}),
            timeout_key="tool_execution_seconds",
            idempotent=True,
            result_normalizer=lambda value, call_id: value.model_copy(
                update={"call_id": call_id}
            ),
        )
    )
    state = _state()
    state.phase = AgentPhase.UPDATE_STATE
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.PROVIDER_DISCOVERY,
        task_mode="execute",
        presentation="text",
        operation="discover_available_map_data",
        location_mode="none",
    )
    compile_native_goal(state, state.route)
    state.max_iterations = 12
    state.model_calls = 1
    state.tool_results = [
        ToolResult(
            call_id="first",
            tool_name="discover_geospatial_capabilities",
            status="success",
            summary="First page",
            data={
                "capabilities": [{"id": "source-0"}],
                "next_cursor": "12",
                "total": 117,
            },
            metadata=ToolExecutionMetadata(duration_ms=0),
        )
    ]
    budget = AgentExecutionBudget(total_seconds=10, hard_max_seconds=10)
    budget.configure_limits(
        max_model_calls=1, max_tool_calls=20, max_state_transitions=128
    )
    request = AgentLoopRequest(
        provider="fake", model="fake", state=state, budget=budget
    )
    messages = []
    outcome = await loop._run_iterations(request, provider, messages, state.route, 0)
    assert pending_catalog_discovery_cursor(state) is None
    assert state.tool_results[-1].data["total"] == 117
    # Nine pages were read by the server; the model only writes the answer.
    assert outcome.stopped_reason == "goal_satisfied"
    assert state.tool_calls == 9
    assert [item["kwargs"]["tool_choice"] for item in provider.requests] == ["none"]
    assert messages == []


###############################################################################
class FakeProvider:
    # -------------------------------------------------------------------------
    def __init__(self, results: list[LLMResult]) -> None:
        self.results = deque(results)
        self.requests: list[dict[str, Any]] = []

    # -------------------------------------------------------------------------
    async def achat(self, request: Any, **kwargs: Any) -> LLMResult:
        self.requests.append({"request": request, "kwargs": kwargs})
        return self.results.popleft()


###############################################################################
class VisionFakeProvider(FakeProvider):
    # -------------------------------------------------------------------------
    def __init__(self, results: list[LLMResult], *, vision: bool | None = True) -> None:
        super().__init__(results)
        self._vision = vision

    # -------------------------------------------------------------------------
    def supports_vision(self, model: str) -> bool | None:
        _ = model
        return self._vision


###############################################################################
class FakeFactory:
    # -------------------------------------------------------------------------
    def __init__(self, provider: FakeProvider) -> None:
        self.provider = provider

    # -------------------------------------------------------------------------
    def get_provider(self, provider: str) -> FakeProvider:
        return self.provider


###############################################################################
class FakeCapabilityRegistry:
    # -------------------------------------------------------------------------
    def mentions_capability(self, _text: str) -> bool:
        return True

    # -------------------------------------------------------------------------
    def names_catalog_entry(self, _text: str) -> bool:
        return False

    # -------------------------------------------------------------------------
    def requests_catalog_entities(self, _text: str) -> bool:
        return False

    # -------------------------------------------------------------------------
    def unserved_source_names(self, _text: str, _executed: list[str]) -> list[str]:
        return []

    # -------------------------------------------------------------------------
    def servable_queries(self, queries: Any) -> list[str]:
        return list(queries)

    # -------------------------------------------------------------------------
    def get_capability(self, capability_id: str) -> dict[str, object] | None:
        if capability_id == "places:hospitals":
            return {"id": capability_id, "provider": "overpass"}
        if capability_id == "tomtom_traffic_flow":
            return {"id": capability_id, "name": "TomTom Traffic Flow"}
        return None

    # -------------------------------------------------------------------------
    def shortlist(self, **kwargs: Any) -> list[dict[str, object]]:
        return [{"id": "places:hospitals"}]

    # -------------------------------------------------------------------------
    def list_basemaps(self) -> list[dict[str, object]]:
        return []


###############################################################################
class FakeRuntimeRegistry:
    # -------------------------------------------------------------------------
    def is_enabled(self, capability_id: str) -> bool:
        return True

    # -------------------------------------------------------------------------
    def supports_mode(self, _capability_id: str, _mode: str) -> bool:
        return True

    # -------------------------------------------------------------------------
    def access_available(self, capability_id: str) -> bool:
        return True


###############################################################################
class EmptyInput(BaseModel):
    pass


###############################################################################
async def _answer_handler(arguments: BaseModel, state: AgentRunState) -> ToolResult:
    return ToolResult(
        call_id="handler-call",
        tool_name="test_tool",
        status="success",
        summary="tool completed",
        metadata=ToolExecutionMetadata(duration_ms=0),
    )


###############################################################################
def _loop(
    provider: FakeProvider,
    *,
    transport_policy: LLMTransportPolicy | None = None,
    capture_store: Any | None = None,
) -> AgentLoop:
    capability_registry = FakeCapabilityRegistry()
    registry = ToolRegistry(runtime_registry=FakeRuntimeRegistry())  # type: ignore[arg-type]
    registry.register(
        RegisteredTool(
            definition=LLMToolDefinition(
                name="route_request",
                description="test route",
                parameters_json_schema=RouteRequestInput.model_json_schema(),
            ),
            input_model=RouteRequestInput,
            handler=_answer_handler,
            domains=frozenset(),
            phases=frozenset({AgentPhase.ROUTE_REQUEST}),
            visibility="internal",
            prerequisites=frozenset(),
            timeout_key="tool_execution_seconds",
            idempotent=True,
            result_normalizer=lambda value, call_id: value.model_copy(
                update={"call_id": call_id}
            ),
        )
    )
    registry.register(
        RegisteredTool(
            definition=LLMToolDefinition(
                name="test_tool",
                description="test",
                parameters_json_schema={"type": "object"},
            ),
            input_model=EmptyInput,
            handler=_answer_handler,
            domains=frozenset(),
            phases=frozenset({AgentPhase.BUILD_TOOL_CONTEXT}),
            visibility="model",
            prerequisites=frozenset({"route"}),
            timeout_key="tool_execution_seconds",
            idempotent=True,
            result_normalizer=lambda value, call_id: value.model_copy(
                update={"call_id": call_id}
            ),
        )
    )
    return AgentLoop(
        provider_factory=FakeFactory(provider),  # type: ignore[arg-type]
        capability_router=CapabilityRouter(
            capability_registry=capability_registry,  # type: ignore[arg-type]
            runtime_registry=FakeRuntimeRegistry(),  # type: ignore[arg-type]
        ),
        tool_registry=registry,
        tool_executor=ToolExecutor(tool_registry=registry),
        transport_policy=transport_policy,
        capture_store=capture_store,
    )


###############################################################################
def _state() -> AgentRunState:
    return AgentRunState(
        request_id="request-1",
        conversation_id="conversation-1",
        phase=AgentPhase.RECEIVE_REQUEST,
        user_message="find hospitals",
    )


###############################################################################
def _route_call() -> LLMResult:
    return LLMResult(
        content="",
        tool_calls=[
            LLMToolCall(
                id="route-1",
                name="route_request",
                arguments={
                    "primary_domain": "data_retrieval",
                    "task_mode": "execute",
                    "presentation": "text",
                    "location_mode": "none",
                    "capability_queries": ["hospitals"],
                },
            )
        ],
    )


###############################################################################
@pytest.mark.asyncio
async def test_loop_routes_exposes_tools_and_finishes_from_final_model_text() -> None:
    provider = FakeProvider(
        [
            _text_route_call(),
            LLMResult(content="Hospitals found."),
        ]
    )
    state = _state()
    outcome = await _loop(provider).run(
        AgentLoopRequest(
            provider="fake",
            model="fake-model",
            state=state,
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
        )
    )

    assert outcome.stopped_reason == "goal_satisfied"
    assert outcome.final_text == "Hospitals found."
    assert [item["stage"] for item in outcome.state.budget_snapshot["stages"]] == [
        "route_request",
        "model_step",
    ]
    assert state.route is not None
    assert state.capability_ids == ["places:hospitals"]
    assert [item["kwargs"]["tool_choice"] for item in provider.requests] == [
        "required",
        "auto",
    ]
    assert provider.requests[0]["request"].provider_session_id == state.conversation_id
    assert state.transition_trace


###############################################################################
def _route_call_with(*, drop: str | None = None, **updates: Any) -> LLMResult:
    arguments = {**(_route_call().tool_calls[0].arguments or {}), **updates}
    arguments.pop(drop or "", None)
    return LLMResult(
        content="",
        tool_calls=[
            LLMToolCall(id="route-1", name="route_request", arguments=arguments)
        ],
    )


###############################################################################
def _text_route_call() -> LLMResult:
    """A route whose answer needs no retrieved data."""

    return _route_call_with(primary_domain="conversation", capability_queries=[])


###############################################################################
async def _run_route(provider: FakeProvider, **options: Any) -> AgentLoopOutcome:
    return await _loop(provider).run(
        AgentLoopRequest(
            provider="fake",
            model="fake-model",
            state=_state(),
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
            max_route_corrections=1,
            **options,
        )
    )


###############################################################################
@pytest.mark.asyncio
async def test_invalid_route_retry_reports_the_failing_fields() -> None:
    provider = FakeProvider(
        [
            _route_call_with(primary_domain="general"),
            _route_call(),
            LLMResult(content="Hospitals found."),
        ]
    )

    events = []

    async def trace(event) -> None:  # noqa: ANN001
        events.append(event)

    outcome = await _run_route(provider, trace_callback=trace)

    # The route is accepted, but no hospital data was retrieved.
    assert outcome.stopped_reason == "insufficient_evidence"
    correction = json.loads(provider.requests[1]["request"].messages[-1]["content"])
    assert correction["route_invalid"] is True
    assert [error["field"] for error in correction["errors"]] == ["primary_domain"]
    validation = [
        event.payload
        for event in events
        if event.payload.get("stage") == "route_validation"
    ]
    assert [event["status"] for event in validation] == ["invalid", "accepted"]
    assert validation[0]["schema_errors"] == [
        {"field": "primary_domain", "code": "enum"}
    ]


###############################################################################
@pytest.mark.asyncio
async def test_final_route_attempt_drops_invalid_optional_scope() -> None:
    malformed = _route_call_with(spatial_scope={"center": "Lyon", "radius": 5})
    provider = FakeProvider(
        [malformed, malformed, LLMResult(content="Hospitals found.")]
    )

    outcome = await _run_route(provider)

    # The route is accepted, but no hospital data was retrieved.
    assert outcome.stopped_reason == "insufficient_evidence"
    assert outcome.state.route is not None
    assert outcome.state.route.spatial_scope is None
    assert outcome.state.route.capability_queries == ["hospitals"]


###############################################################################
@pytest.mark.asyncio
async def test_route_missing_required_field_is_never_salvaged() -> None:
    incomplete = _route_call_with(drop="task_mode")
    provider = FakeProvider([incomplete, incomplete])

    outcome = await _run_route(provider)

    assert outcome.stopped_reason == "failed"
    assert outcome.final_text == (
        "The selected model did not produce a valid route, so no map-data "
        "tool ran. Try naming the place and the data or map change you want."
    )


###############################################################################
@pytest.mark.asyncio
async def test_plain_text_reply_instead_of_route_call_falls_back_to_conversation() -> (
    None
):
    provider = FakeProvider(
        [
            LLMResult(content="Hello!"),
            LLMResult(content="Hello!"),
            LLMResult(content="Hello! How can I help?"),
        ]
    )

    outcome = await _run_route(provider)

    assert outcome.stopped_reason == "goal_satisfied"
    assert outcome.state.route is not None
    assert outcome.state.route.primary_domain is CapabilityDomain.CONVERSATION
    assert (
        "No tool call was returned"
        in provider.requests[1]["request"].messages[-1]["content"]
    )


###############################################################################
@pytest.mark.asyncio
async def test_final_route_attempt_infers_execute_for_a_map_route_without_task_mode() -> (
    None
):
    incomplete = _route_call_with(drop="task_mode", presentation="map")
    provider = FakeProvider(
        [incomplete, incomplete, *(LLMResult(content="Done.") for _ in range(4))]
    )

    outcome = await _run_route(provider)

    assert outcome.state.route is not None
    assert outcome.state.route.task_mode == "execute"


###############################################################################
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "unusable", ["", "<｜DSML｜ calls><｜DSML｜ invoke name='list_capabilities'>"]
)
async def test_conversation_with_unusable_answers_uses_the_reserved_answer_call(
    unusable: str,
) -> None:
    conversation = _route_call_with(
        primary_domain="conversation", task_mode="answer", capability_queries=[]
    )
    provider = FakeProvider(
        [conversation, LLMResult(content=unusable), LLMResult(content="Canberra.")]
    )
    outcome = await _loop(provider).run(
        AgentLoopRequest(
            provider="fake",
            model="fake-model",
            state=_state(),
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
            max_model_calls=2,
        )
    )

    assert outcome.stopped_reason == "goal_satisfied"
    assert outcome.final_text == "Canberra."
    # An empty assistant turn is not replayed to the model.
    assert all(
        message.get("content") != unusable
        for message in provider.requests[-1]["request"].messages
        if message.get("role") == "assistant"
    )


###############################################################################
@pytest.mark.asyncio
async def test_empty_answer_truncated_by_output_cap_fails_and_sends_global_cap(
    caplog: pytest.LogCaptureFixture,
) -> None:
    from server.services.llm.context_budget import (
        request_output_token_cap,
        resolve_model_context_profile,
    )

    caplog.set_level(logging.WARNING, logger="server.services.llm.context_budget")
    conversation = _route_call_with(
        primary_domain="conversation", task_mode="answer", capability_queries=[]
    )
    provider = FakeProvider(
        [conversation, LLMResult(content="", finish_reason="length")]
    )
    outcome = await _loop(provider).run(
        AgentLoopRequest(
            provider="fake",
            model="fake-model",
            state=_state(),
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
            max_model_calls=2,
            max_output_tokens=4096,
            context_profile_metadata={
                "context_profile_provider": "fake",
                "context_profile_model": "fake-model",
                "context_window_tokens": 1_000_000,
                "maximum_output_tokens": 384_000,
            },
        )
    )

    assert outcome.stopped_reason == "failed"
    assert "Max output tokens" in outcome.final_text
    llm_request = provider.requests[-1]["request"]
    assert llm_request.metadata["max_tokens"] == 4096
    assert llm_request.metadata["maximum_output_tokens"] == 384_000
    profile = resolve_model_context_profile(
        "fake", "fake-model", metadata=llm_request.metadata
    )
    assert profile is not None
    assert profile.maximum_output_tokens == 384_000
    assert request_output_token_cap(llm_request) == 4096
    assert "Ignoring conflicting maximum output metadata aliases" not in caplog.text


###############################################################################
@pytest.mark.parametrize(
    "text,expected",
    [
        (
            "What would you like me to show? Name a place or dataset.",
            "clarification_required",
        ),
        ("Here is the map.", "no_progress"),
    ],
)
def test_question_instead_of_unresolved_place_is_a_clarification(
    text: str, expected: str
) -> None:
    route = CapabilityRoute(
        primary_domain=CapabilityDomain.MAP_RENDERING,
        task_mode="execute",
        presentation="map",
        location_mode="target",
    )
    state = _state()
    state.user_message = "Show it"
    state.completion_contract = CompletionContract(
        operation="show", requirements=["location_resolved"]
    )

    stop = evaluate_text_stop(
        state, route, text, available_tools=["resolve_geospatial_location"]
    )

    assert stop == (expected, text)


###############################################################################
def test_native_route_promotes_the_execution_profile_once() -> None:
    simple_budget = AgentExecutionBudget(
        total_seconds=90,
        hard_max_seconds=300,
        simple_run_seconds=150,
    )
    complex_budget = AgentExecutionBudget(
        total_seconds=90,
        hard_max_seconds=300,
        simple_run_seconds=150,
    )
    simple_route = CapabilityRoute(
        primary_domain=CapabilityDomain.DATA_RETRIEVAL,
        task_mode="execute",
        presentation="text",
        location_mode="none",
        capability_queries=["weather"],
    )
    complex_route = simple_route.model_copy(
        update={"presentation": "map", "location_mode": "target"}
    )

    assert budget_profile(simple_route) == "simple"
    assert budget_profile(complex_route) == "complex"
    simple_budget.promote(budget_profile(simple_route))
    complex_budget.promote(budget_profile(complex_route))

    assert simple_budget.total_seconds == 150
    assert complex_budget.total_seconds == 300


###############################################################################
def test_verified_render_closes_map_completion_contract() -> None:
    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.MAP_RENDERING,
        task_mode="execute",
        presentation="map",
        location_mode="target",
        capability_queries=["map"],
    )
    state.completion_contract = CompletionContract(
        operation="map",
        requirements=[],
        map_preparation_required=True,
        render_verification_required=True,
        render_verified=True,
    )
    state.render_verified = True
    state.render_observations = [
        RenderObservation(
            map_session_id="map-1",
            collection_revision=1,
            attempt=1,
            status="ready",
            checks={"viewport_valid": True},
            recovery="continue",
        )
    ]

    stop = evaluate_text_stop(
        state,
        state.route,
        "The map is ready.",
        available_tools=["apply_map_plan"],
    )

    assert stop == ("goal_satisfied", "The map is ready.")


###############################################################################
@pytest.mark.parametrize(
    ("failure_codes", "blocked"),
    [
        (["render_timeout"], False),
        (["render_timeout", "render_timeout"], True),
        (["render_failed"], True),
        (["render_timeout", "render_failed"], True),
    ],
)
def test_identical_map_plan_is_retried_once_only_after_a_render_timeout(
    failure_codes: list[str], blocked: bool
) -> None:
    state = _state()
    state.render_observations = [
        RenderObservation(
            map_session_id="map-1",
            collection_revision=1,
            attempt=attempt,
            status="failed",
            failure_code=code,
            action_fingerprint="plan-a",
        )
        for attempt, code in enumerate(failure_codes, start=1)
    ]

    assert render_retry_blocked(state, "plan-a") is blocked
    assert render_retry_blocked(state, "plan-b") is False


###############################################################################
def test_render_recovery_exhaustion_preserves_first_failure_cause() -> None:
    state = _state()
    state.render_attempts = 2
    state.render_retry_exhausted = True
    state.render_observations = [
        RenderObservation(
            map_session_id="map-1",
            collection_revision=1,
            attempt=1,
            status="failed",
            checks={"required_sources_loaded": False},
            failure_code="missing_source",
            failure_stage="maplibre",
            failure_summary="The selected source was not registered.",
            recovery="revise_map",
        ),
        RenderObservation(
            map_session_id="map-2",
            collection_revision=2,
            attempt=2,
            status="failed",
            checks={"required_layers_present": False},
            failure_code="generic_validation",
            failure_stage="backend_validation",
            failure_summary="A later generic validation check failed.",
            recovery="terminal",
        ),
    ]
    loop = _loop(FakeProvider([]))
    outcome = loop._outcome(  # pyright: ignore[reportPrivateUsage]
        state,
        "The map renderer did not produce a verified result.",
        "render_recovery_exhausted",
        AgentLoopRequest(
            provider="fake",
            model="fake-model",
            state=state,
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
        ),
    )

    assert "The selected source was not registered." in outcome.final_text
    assert "A later generic validation check failed." not in outcome.final_text
    # There was no map before this run, so none is "still shown".
    assert "previous map" not in outcome.final_text


###############################################################################
def test_failed_render_requires_a_new_map_candidate_for_tool_progress() -> None:
    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.MAP_RENDERING,
        task_mode="execute",
        presentation="map",
        location_mode="target",
        capability_queries=["map"],
    )
    state.render_observations = [
        RenderObservation(
            map_session_id="map-1",
            collection_revision=1,
            attempt=1,
            status="failed",
            checks={"required_sources_loaded": False},
            failure_code="missing_source",
            failure_stage="maplibre",
            failure_summary="The selected source was not registered.",
            action_fingerprint="failed-map-action",
            recovery="revise_map",
        )
    ]
    discovery = ToolResult(
        call_id="discovery-1",
        tool_name="discover_geospatial_capabilities",
        status="success",
        summary="Discovery completed.",
        metadata=ToolExecutionMetadata(duration_ms=0),
    )
    failed_map = ToolResult(
        call_id="map-repeat-1",
        tool_name="apply_map_plan",
        status="failed",
        summary="The same map action was rejected.",
        metadata=ToolExecutionMetadata(duration_ms=0),
    )

    expected = (
        "no_progress",
        "The map could not be corrected after it failed its display check.",
    )
    assert (
        evaluate_stop(
            state,
            [discovery],
            max_consecutive_tool_failures=3,
            max_validation_corrections=2,
            max_discovery_attempts=2,
        )
        == expected
    )
    assert (
        evaluate_stop(
            state,
            [failed_map],
            max_consecutive_tool_failures=3,
            max_validation_corrections=2,
            max_discovery_attempts=2,
        )
        == expected
    )


###############################################################################
@pytest.mark.asyncio
async def test_tool_turn_no_progress_after_render_failure_gets_bounded_correction() -> (
    None
):
    provider = FakeProvider(
        [
            LLMResult(
                content="",
                tool_calls=[LLMToolCall(id="tool-1", name="test_tool", arguments={})],
            ),
            LLMResult(
                content="",
                tool_calls=[LLMToolCall(id="tool-2", name="test_tool", arguments={})],
            ),
        ]
    )
    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.DATA_RETRIEVAL,
        task_mode="execute",
        presentation="map",
        location_mode="none",
        capability_queries=["map"],
    )
    state.render_observations = [
        RenderObservation(
            map_session_id="map-1",
            collection_revision=1,
            attempt=1,
            status="failed",
            checks={"required_sources_loaded": False},
            failure_code="missing_source",
            failure_stage="maplibre",
            failure_summary="The selected source was not registered.",
            action_fingerprint="failed-map-action",
            recovery="revise_map",
        )
    ]

    outcome = await _loop(provider).run(
        AgentLoopRequest(
            provider="fake",
            model="fake-model",
            state=state,
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
            max_no_progress_corrections=1,
        )
    )
    assert outcome.stopped_reason == "no_progress"
    assert state.no_progress_corrections == 1
    assert [
        item["observation_type"]
        for item in state.relevant_tool_outcomes
        if isinstance(item, dict) and "observation_type" in item
    ] == ["failed_render_recovery"]
    assert provider.requests[1]["kwargs"]["tool_choice"] == "auto"


###############################################################################
@pytest.mark.asyncio
async def test_verified_render_emits_tools_disabled_finalization_trace() -> None:
    provider = FakeProvider([LLMResult(content="Verified map summary.")])
    events = []

    async def trace(event) -> None:  # noqa: ANN001
        events.append(event)

    request = AgentLoopRequest(
        provider="fake",
        model="fake-model",
        state=_state(),
        budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
        trace_callback=trace,
    )
    answer = await _loop(provider)._finalize_verified_render(  # pyright: ignore[reportPrivateUsage]
        request,
        provider,
        [],
    )

    assert answer == "Verified map summary."
    finalization = [
        event
        for event in events
        if event.kind in {"finalization_started", "finalization_completed"}
    ]
    assert [event.kind for event in finalization] == [
        "finalization_started",
        "finalization_completed",
    ]
    assert all(event.payload["tools_exposed"] == 0 for event in finalization)
    assert all(event.payload["tool_choice"] == "none" for event in finalization)
    assert [event.payload["model_call_index"] for event in finalization] == [0, 1]
    assert set(finalization[0].payload) == {
        "request_id",
        "conversation_id",
        "provider",
        "model",
        "reason",
        "tools_exposed",
        "tool_choice",
        "model_call_index",
    }
    assert set(finalization[1].payload) == {
        "request_id",
        "conversation_id",
        "provider",
        "model",
        "reason",
        "tools_exposed",
        "tool_choice",
        "model_call_index",
        "outcome",
    }
    assert all(
        key not in event.payload
        for event in finalization
        for key in ("content", "messages", "tool_calls", "reasoning")
    )
    assert provider.requests[0]["kwargs"]["tool_choice"] == "none"
    assert provider.requests[0]["kwargs"]["tools"] is None


###############################################################################
@pytest.mark.asyncio
async def test_verified_single_place_map_reports_coordinates_without_another_model_call() -> (
    None
):
    provider = FakeProvider([])
    state = _state()
    state.user_message = "Map the Colosseum and return decimal coordinates."
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.MAP_RENDERING,
        task_mode="execute",
        presentation="both",
        location_mode="target",
        target_refs=["Colosseum"],
    )
    state.completion_contract = CompletionContract(operation="show_location_on_map")
    state.render_verified = True
    state.active_map_session = MapSession(
        session_id="map-colosseum",
        resolved_location=ResolvedLocation(
            label="Colosseum, Rome",
            latitude=41.8909,
            longitude=12.4919,
        ),
        basemap_id="osm_default",
        viewport=ViewportPolicy(center_latitude=41.8909, center_longitude=12.4919),
        basemap={"id": "osm_default", "label": "OpenStreetMap"},
        overlay_collection=OverlayCollectionState(revision=1),
    )
    answer = await _loop(provider)._finalize_verified_render(  # pyright: ignore[reportPrivateUsage]
        AgentLoopRequest(
            provider="fake",
            model="fake-model",
            state=state,
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
        ),
        provider,
        [],
    )
    assert "The map now shows Colosseum, Rome on the OpenStreetMap basemap." in answer
    assert "latitude 41.8909, longitude 12.4919" in answer
    assert not provider.requests


###############################################################################
@pytest.mark.asyncio
@pytest.mark.parametrize("bar", ["｜", "｜｜", "|"])
async def test_verified_render_suppresses_raw_dsml_finalization_content(
    bar: str,
) -> None:
    protocol_content = (
        f"<{bar}DSML{bar} calls>\n<{bar}DSML{bar} invoke "
        'name="apply_map_plan">fit_location="florence, italy"'
    )
    provider = FakeProvider([LLMResult(content=protocol_content)] * 2)
    events = []

    async def trace(event) -> None:  # noqa: ANN001
        events.append(event)

    answer = await _loop(provider)._finalize_verified_render(  # pyright: ignore[reportPrivateUsage]
        AgentLoopRequest(
            provider="fake",
            model="fake-model",
            state=_state(),
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
            trace_callback=trace,
        ),
        provider,
        [],
    )

    assert answer == "The map was updated and confirmed in the browser."
    assert "DSML" not in answer
    completed = [event for event in events if event.kind == "finalization_completed"]
    assert len(completed) == 1
    assert completed[0].payload["outcome"] == "protocol_text_suppressed"


###############################################################################
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "violation",
    [
        LLMResult(content='<|DSML| calls>\n<|DSML| invoke name="inspect_evidence">'),
        LLMResult(
            content=None,
            tool_calls=[LLMToolCall(id="late", name="inspect_evidence", arguments={})],
        ),
    ],
)
async def test_final_turn_corrects_an_attempted_tool_call_once(
    violation: LLMResult,
) -> None:
    provider = FakeProvider([violation, LLMResult(content="It lies at 487 m.")])

    answer = await _loop(provider)._terminal_synthesis(  # pyright: ignore[reportPrivateUsage]
        AgentLoopRequest(
            provider="fake",
            model="fake-model",
            state=_state(),
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
        ),
        provider,
        [],
        reason="goal_satisfied",
    )

    assert answer == "It lies at 487 m."
    assert len(provider.requests) == 2


###############################################################################
@pytest.mark.asyncio
async def test_verified_map_state_finalization_uses_committed_overlays() -> None:
    provider = FakeProvider(
        [LLMResult(content="The FEMA flood zones were retained successfully.")]
    )
    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.MAP_STATE,
        task_mode="execute",
        presentation="map",
        location_mode="target",
        operation="remove_layer",
    )
    state.active_map_session = MapSession(
        session_id="map-2",
        resolved_location=ResolvedLocation(
            label="New Orleans",
            latitude=29.9511,
            longitude=-90.0715,
        ),
        basemap_id="osm_default",
        viewport=ViewportPolicy(
            center_latitude=29.9511,
            center_longitude=-90.0715,
        ),
        basemap={"id": "osm_default", "label": "OpenStreetMap"},
        overlay_collection=OverlayCollectionState(revision=2),
    )

    answer = await _loop(provider)._finalize_verified_render(  # pyright: ignore[reportPrivateUsage]
        AgentLoopRequest(
            provider="fake",
            model="fake-model",
            state=state,
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
        ),
        provider,
        [],
    )

    assert answer == (
        "Map state update verified in the browser. "
        "Basemap: OpenStreetMap. Visible overlays: none."
    )


###############################################################################
def test_native_goal_compiles_deterministic_completion_contract() -> None:
    state = _state()
    route = CapabilityRoute(
        primary_domain=CapabilityDomain.DATA_RETRIEVAL,
        task_mode="execute",
        presentation="both",
        location_mode="target",
        capability_queries=["hospitals"],
        operation="filter",
        target_refs=["target-1"],
        temporal_scope={
            "mode": "historical",
            "start_time_iso": "2026-09-01T00:00:00+00:00",
            "end_time_iso": "2026-09-02T00:00:00+00:00",
            "granularity": "none",
            "aggregation": "none",
        },
        spatial_scope={
            "kind": "bbox",
            "relationship": "in",
            "target_refs": ["target-1"],
        },
        filters={"category": "hospital"},
    )

    compile_native_goal(state, route)

    assert state.goal is not None
    assert state.goal.operation == "filter"
    assert state.goal.temporal_scope["mode"] == "historical"
    assert state.goal.spatial_scope[0]["kind"] == "bbox"
    assert state.goal.filters == {"category": "hospital"}
    assert state.completion_contract is not None
    assert state.completion_contract.requirements == [
        "location_resolved",
        "required_data_retrieved",
        "temporal_scope_applied",
        "spatial_scope_applied",
        "map_candidate_prepared",
    ]
    assert state.completion_contract.evidence_required is True
    assert state.completion_contract.map_preparation_required is True
    assert state.completion_contract.temporal_scope_required is True
    assert state.completion_contract.spatial_scope_required is True


###############################################################################
def test_route_revision_cannot_drop_the_data_obligation() -> None:
    state = _state()
    data_route = CapabilityRoute(
        primary_domain=CapabilityDomain.DATA_RETRIEVAL,
        secondary_domains=[CapabilityDomain.MAP_RENDERING],
        task_mode="execute",
        presentation="map",
        location_mode="target",
        capability_queries=["administrative boundaries"],
        operation="show",
        target_refs=["Canton Ticino"],
    )
    compile_native_goal(state, data_route)
    previous = state.completion_contract
    assert previous is not None and "required_data_retrieved" in previous.requirements

    compile_native_goal(
        state,
        data_route.model_copy(
            update={"primary_domain": CapabilityDomain.MAP_RENDERING}
        ),
    )
    assert state.completion_contract is not None
    assert "required_data_retrieved" not in state.completion_contract.requirements
    keep_data_obligation(state, previous)

    contract = state.completion_contract
    assert contract is not None
    assert "required_data_retrieved" in contract.requirements
    assert contract.evidence_required is True
    assert contract.data_requirement == "provider_data"
    assert "required_data_retrieved" in state.completion_requirements


###############################################################################
def test_text_coordinate_resolution_does_not_require_provider_evidence() -> None:
    state = _state()
    route = CapabilityRoute(
        primary_domain=CapabilityDomain.PLACE_SEARCH,
        task_mode="execute",
        presentation="text",
        location_mode="target",
        operation="resolve_location",
        target_refs=["Colosseum, Rome"],
        # A router may label the lookup "current"; no data can satisfy that.
        temporal_scope=AgentTemporalScope(mode="current"),
    )

    compile_native_goal(state, route)

    assert state.completion_contract is not None
    assert state.completion_contract.data_requirement == "none"
    assert state.completion_contract.requirements == ["location_resolved"]
    assert state.completion_contract.evidence_required is False

    state.route = route
    state.location_refs["colosseum, rome"] = ResolvedLocation(
        label="Colosseum, Rome",
        latitude=41.8909421,
        longitude=12.491903,
        confidence=0.87,
        location_type="monument",
    )
    state.tool_results.append(
        ToolResult(
            call_id="resolve-colosseum",
            tool_name="resolve_geospatial_location",
            status="success",
            summary="Resolved Colosseum, Rome.",
            data={"target_id": "colosseum, rome"},
            metadata=ToolExecutionMetadata(duration_ms=0),
        )
    )

    checks = completion_checks(state)

    assert checks["location_resolved"] is True
    assert checks["required_data_retrieved"] is True
    assert pending_native_requirements(state) == []


###############################################################################
@pytest.mark.parametrize(
    "analysis",
    [None, AgentAnalysisIntent(kind="rank", metric="depth_km", top_k=1)],
    ids=["plain", "ranking"],
)
def test_text_evidence_inspection_requires_only_a_saved_inspection_result(
    analysis: AgentAnalysisIntent | None,
) -> None:
    # "Which of those was the deepest?" ranks records already retrieved, so it
    # needs neither a new fetch nor derived result locations.
    state = _state()
    route = CapabilityRoute(
        primary_domain=CapabilityDomain.DATA_RETRIEVAL,
        task_mode="execute",
        presentation="text",
        location_mode="none",
        operation="inspect_evidence",
        analysis=analysis,
    )

    compile_native_goal(state, route)

    assert state.completion_contract is not None
    assert state.completion_contract.data_requirement == "none"
    assert state.completion_contract.requirements == ["evidence_inspected"]
    assert state.completion_contract.evidence_required is False

    state.tool_results.append(
        ToolResult(
            call_id="inspect-evidence",
            tool_name="inspect_evidence",
            status="success",
            summary="Inspected evidence using the sample view.",
            data={"evidence_id": "evidence-1", "records": []},
            metadata=ToolExecutionMetadata(duration_ms=0),
        )
    )

    checks = completion_checks(state)

    assert checks["evidence_inspected"] is True
    assert pending_native_requirements(state) == []


###############################################################################
def test_map_add_route_requires_provider_data_when_data_retrieval_is_secondary() -> (
    None
):
    state = _state()
    route = CapabilityRoute(
        primary_domain=CapabilityDomain.MAP_RENDERING,
        secondary_domains=[CapabilityDomain.DATA_RETRIEVAL],
        task_mode="execute",
        presentation="map",
        location_mode="target",
        capability_queries=["earthquakes"],
        operation="add_layer",
        target_refs=["earthquakes", "Japan"],
        spatial_scope={
            "kind": "administrative_geometry",
            "relationship": "around",
            "target_refs": ["Japan"],
        },
    )

    compile_native_goal(state, route)

    assert state.completion_contract is not None
    assert state.completion_contract.data_requirement == "provider_data"
    assert "required_data_retrieved" in state.completion_contract.requirements


###############################################################################
def test_capability_discovery_route_completes_on_catalog_result() -> None:
    state = _state()
    route = CapabilityRoute(
        primary_domain=CapabilityDomain.PROVIDER_DISCOVERY,
        secondary_domains=[
            CapabilityDomain.PLACE_SEARCH,
            CapabilityDomain.MAP_RENDERING,
        ],
        task_mode="execute",
        presentation="text",
        location_mode="target",
        capability_queries=["geospatial data layers", "points of interest"],
        operation="discover_available_map_data",
        target_refs=["Florence, Italy"],
        spatial_scope={
            "kind": "administrative_geometry",
            "relationship": "in",
            "target_refs": ["Florence, Italy"],
        },
    )

    compile_native_goal(state, route)

    assert state.completion_contract is not None
    assert state.completion_contract.data_requirement == "none"
    assert state.completion_contract.requirements == [
        "location_resolved",
        "capabilities_discovered",
    ]
    assert state.completion_contract.spatial_scope_required is False

    state.location_refs["florence, italy"] = ResolvedLocation(
        label="Florence, Tuscany, Italy", latitude=43.7696, longitude=11.2558
    )
    state.tool_results.append(
        ToolResult(
            call_id="discover-1",
            tool_name="discover_geospatial_capabilities",
            status="success",
            summary="Found 8 eligible capabilities.",
            data={"capabilities": [], "next_cursor": None, "total": 8},
            metadata=ToolExecutionMetadata(duration_ms=1),
        )
    )

    assert completion_checks(state)["capabilities_discovered"] is True
    assert pending_native_requirements(state) == []

    state.tool_results[-1] = state.tool_results[-1].model_copy(
        update={"data": {"capabilities": [], "next_cursor": "12", "total": 20}}
    )
    assert completion_checks(state)["capabilities_discovered"] is False
    continuation = pending_catalog_discovery_cursor(state)
    assert continuation == "12"

    state.tool_results[-1] = state.tool_results[-1].model_copy(
        update={"data": {"capabilities": [], "next_cursor": None, "total": 20}}
    )
    assert pending_catalog_discovery_cursor(state) is None


###############################################################################
def test_provider_directory_retains_layer_ids_and_completes_on_last_page() -> None:
    state = _state()
    route = CapabilityRoute(
        primary_domain=CapabilityDomain.PROVIDER_DISCOVERY,
        task_mode="execute",
        presentation="text",
        capability_queries=["snow cover"],
        operation="discover_available_map_data",
    )
    compile_native_goal(state, route)
    layers = [
        {"layer_id": f"MODIS_Terra_{i}", "title": "Snow", "time_extent": "x" * 1500}
        for i in range(10)
    ]
    for cursor in ("10", None):
        result = ToolResult(
            call_id=f"page-{cursor}",
            tool_name="discover_geospatial_provider_layers",
            status="success",
            summary="Found 10 provider-native layers for gibs.",
            data={"provider": "gibs", "layers": layers, "next_cursor": cursor},
            metadata=ToolExecutionMetadata(duration_ms=1),
        )
        observation = ModelObservation.from_tool_result(result)
        assert observation.pagination == {"next_cursor": cursor}
        assert isinstance(observation.result, dict)
        assert [item["layer_id"] for item in observation.result["layers"]] == [
            item["layer_id"] for item in layers
        ]
        state.tool_results.append(result)
        checks = completion_checks(state)
        assert checks["capabilities_discovered"] is (cursor is None)
        assert pending_catalog_discovery_cursor(state) is None
    assert "MODIS_Terra_9" in discovery_findings(state)


###############################################################################
def test_empty_catalog_discovery_can_complete_as_a_reportable_result() -> None:
    state = _state()
    route = CapabilityRoute(
        primary_domain=CapabilityDomain.PROVIDER_DISCOVERY,
        task_mode="execute",
        presentation="text",
        location_mode="target",
        operation="discover_available_map_data",
    )
    compile_native_goal(state, route)
    state.discovery_attempts = 2
    empty_result = ToolResult(
        call_id="discover-empty",
        tool_name="discover_geospatial_capabilities",
        status="valid_empty",
        summary="No eligible capabilities matched the request.",
        data={"capabilities": [], "next_cursor": None, "total": 0},
        metadata=ToolExecutionMetadata(duration_ms=1),
    )

    assert (
        evaluate_stop(
            state,
            [empty_result],
            max_consecutive_tool_failures=3,
            max_validation_corrections=3,
            max_discovery_attempts=2,
        )
        is None
    )


###############################################################################
def test_coverage_rejection_stops_only_without_an_in_coverage_alternative() -> None:
    state = _state()
    route = CapabilityRoute(
        primary_domain=CapabilityDomain.DATA_RETRIEVAL,
        task_mode="execute",
        presentation="map",
        location_mode="target",
        operation="show_on_map",
    )
    coverage = "Capability is outside its declared geographic coverage."
    rejected = ToolResult(
        call_id="describe-noaa",
        tool_name="describe_geospatial_capability",
        status="failed",
        summary=coverage,
        error=ToolExecutionError(
            error_type="policy_rejection",
            code="policy_rejection",
            message=coverage,
            retryable=False,
            recovery="request_user_input",
        ),
        metadata=ToolExecutionMetadata(duration_ms=0),
    )
    described = ToolResult(
        call_id="describe-rainviewer",
        tool_name="describe_geospatial_capability",
        status="success",
        summary="Described geospatial capability rainviewer_precipitation_radar.",
        metadata=ToolExecutionMetadata(duration_ms=0),
    )

    def _stop(results: list[ToolResult]) -> tuple[str, str] | None:
        return evaluate_stop(
            state,
            results,
            max_consecutive_tool_failures=3,
            max_validation_corrections=3,
            max_discovery_attempts=2,
        )

    assert _stop([rejected]) == ("clarification_required", coverage)
    assert state.clarification_options == []
    assert _stop([rejected, described]) is None

    ambiguous = rejected.model_copy(
        update={"data": {"options": ["Springfield, Illinois", "Springfield, Missouri"]}}
    )
    assert _stop([ambiguous]) == ("clarification_required", coverage)
    assert state.clarification_options == [
        "Springfield, Illinois",
        "Springfield, Missouri",
    ]
    clarify_route = route.model_copy(
        update={"task_mode": "clarify", "clarification_options": ["A", "B"]}
    )
    assert evaluate_text_stop(state, clarify_route, "Which?") == (
        "clarification_required",
        "Which?",
    )
    assert state.clarification_options == ["A", "B"]

    # Data already retrieved is never given up for a question about a source.
    state.tool_results.append(
        described.model_copy(update={"tool_name": "execute_geospatial_capability"})
    )
    assert _stop([rejected]) is None


###############################################################################
def test_a_date_without_imagery_names_the_layer_and_the_source_it_replaced() -> None:
    state = _state()
    state.user_message = (
        "Show NASA GIBS MODIS true color imagery over Sicily for 15 July 2024."
    )
    no_imagery = ToolResult(
        call_id="execute-viirs",
        tool_name="execute_geospatial_capability",
        status="valid_empty",
        summary="No imagery for 2024-07-15.",
        metadata=ToolExecutionMetadata(
            capability_id="VIIRS_NOAA20_CorrectedReflectance_TrueColor",
            capability_label="True Color Satellite (VIIRS, Daily)",
            duration_ms=1,
            coverage={
                "temporal_scope_satisfied": False,
                "latest_available_date": "2026-11-02",
            },
        ),
    )
    state.tool_results = [no_imagery]
    state.unserved_source_names = ["MODIS"]

    reason, text = evaluate_stop(
        state,
        [no_imagery],
        max_consecutive_tool_failures=3,
        max_validation_corrections=3,
        max_discovery_attempts=2,
    ) or ("", "")

    assert reason == "insufficient_evidence"
    # The user learns which layer had no imagery, and that it is not MODIS.
    assert text.startswith(
        "The request names MODIS, but the result comes from True Color "
        "Satellite (VIIRS, Daily). True Color Satellite (VIIRS, Daily) has no "
        "imagery for the requested date."
    )


###############################################################################
def test_exhausted_discovery_after_provider_failure_names_the_provider() -> None:
    state = _state()
    state.discovery_attempts = 2
    state.tool_results = [
        ToolResult(
            call_id="execute-overpass",
            tool_name="execute_geospatial_capability",
            status="failed",
            summary="The provider did not respond within its execution deadline.",
            error=ToolExecutionError(
                error_type="timeout",
                code="provider_timeout",
                message="The provider did not respond within its execution deadline.",
                retryable=False,
                recovery="replan",
                timeout_origin="provider_transport",
            ),
            metadata=ToolExecutionMetadata(
                capability_id="overpass_poi_amenities",
                provider_id="overpass",
                duration_ms=20000,
            ),
        )
    ]
    empty_result = ToolResult(
        call_id="discover-empty",
        tool_name="discover_geospatial_capabilities",
        status="valid_empty",
        summary="No eligible capabilities matched the request.",
        data={"capabilities": [], "next_cursor": None, "total": 0},
        metadata=ToolExecutionMetadata(duration_ms=1),
    )

    stop = evaluate_stop(
        state,
        [empty_result],
        max_consecutive_tool_failures=3,
        max_validation_corrections=3,
        max_discovery_attempts=2,
    )

    # The user must learn that the source failed, not that nothing matched.
    assert stop == (
        "insufficient_evidence",
        "The overpass provider did not respond within its execution deadline, "
        "and no alternative capability matched the request after discovery.",
    )
    failed_source = state.tool_results[0]
    state.tool_results.append(
        failed_source.model_copy(update={"status": "success", "error": None})
    )
    # Data from another source keeps the run going so it reaches the user.
    assert (
        evaluate_stop(
            state,
            [empty_result],
            max_consecutive_tool_failures=3,
            max_validation_corrections=3,
            max_discovery_attempts=2,
        )
        is None
    )
    state.tool_results = []
    assert evaluate_stop(
        state,
        [empty_result],
        max_consecutive_tool_failures=3,
        max_validation_corrections=3,
        max_discovery_attempts=2,
    ) == (
        "insufficient_evidence",
        "No supported capability matched the request after discovery.",
    )


###############################################################################
def test_text_geocode_resolution_satisfies_data_and_spatial_completion() -> None:
    state = _state()
    route = CapabilityRoute(
        primary_domain=CapabilityDomain.PLACE_SEARCH,
        task_mode="execute",
        presentation="text",
        location_mode="target",
        capability_queries=["geocode"],
        operation="geocode",
        target_refs=["Rome, Italy"],
        spatial_scope={
            "kind": "point",
            "relationship": "at",
            "target_refs": ["Rome, Italy"],
        },
    )
    state.route = route
    compile_native_goal(state, route)
    state.location_refs["rome, italy"] = ResolvedLocation(
        label="Rome, Italy",
        latitude=41.9028,
        longitude=12.4964,
        confidence=0.95,
        location_type="city",
    )
    state.tool_results.append(
        ToolResult(
            call_id="resolve-rome",
            tool_name="resolve_geospatial_location",
            status="success",
            summary="Resolved Rome, Italy.",
            data={
                "target_id": "rome, italy",
                "coordinates": [12.4964, 41.9028],
            },
            metadata=ToolExecutionMetadata(duration_ms=0),
        )
    )

    checks = completion_checks(state)

    assert checks["required_data_retrieved"] is True
    assert checks["spatial_scope_applied"] is True
    assert pending_native_requirements(state) == []


###############################################################################
def test_location_only_map_recovery_requires_a_single_resolved_location() -> None:
    state = _state()
    route = CapabilityRoute(
        primary_domain=CapabilityDomain.MAP_RENDERING,
        task_mode="execute",
        presentation="map",
        location_mode="target",
        capability_queries=["place search", "map viewport"],
    )
    compile_native_goal(state, route)
    state.location_refs["great barrier reef, australia"] = ResolvedLocation(
        label="Great Barrier Reef, Australia",
        latitude=-16.35,
        longitude=145.9,
        confidence=0.87,
        location_type="reef",
    )
    assert needs_location_only_map_recovery(state, route)

    state.location_refs["australia"] = state.location_refs[
        "great barrier reef, australia"
    ]
    assert not needs_location_only_map_recovery(state, route)
    state.route = route
    state.tool_results.append(
        ToolResult(
            call_id="resolve-reef",
            tool_name="resolve_geospatial_location",
            status="success",
            summary="Resolved Great Barrier Reef, Australia.",
            data={"target_id": "great barrier reef, australia"},
            metadata=ToolExecutionMetadata(duration_ms=0),
        )
    )
    assert completion_checks(state)["required_data_retrieved"] is False


###############################################################################
def test_location_only_map_recovery_accepts_duplicate_same_location_results() -> None:
    state = _state()
    route = CapabilityRoute(
        primary_domain=CapabilityDomain.MAP_RENDERING,
        task_mode="execute",
        presentation="map",
        location_mode="target",
        capability_queries=["place search", "map viewport"],
    )
    compile_native_goal(state, route)
    state.location_refs["kilimanjaro, tanzania"] = ResolvedLocation(
        label="Kilimanjaro, Tanzania",
        latitude=-3.0786,
        longitude=37.4198,
        confidence=0.81,
        location_type="massif",
    )
    for call_id in ("resolve-1", "resolve-2"):
        state.tool_results.append(
            ToolResult(
                call_id=call_id,
                tool_name="resolve_geospatial_location",
                status="success",
                summary="Resolved Kilimanjaro, Tanzania.",
                data={"target_id": "Kilimanjaro, Tanzania"},
                metadata=ToolExecutionMetadata(duration_ms=0),
            )
        )

    assert location_only_map_recovery_ref(state, route) == ("kilimanjaro, tanzania")  # pyright: ignore[reportPrivateUsage]
    assert needs_location_only_map_recovery(state, route)


###############################################################################
@pytest.mark.asyncio
async def test_location_only_map_recovery_replaces_stale_failure_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = FakeProvider([LLMResult(content="The map cannot be prepared.")])
    loop = _loop(provider)
    route = CapabilityRoute(
        primary_domain=CapabilityDomain.MAP_RENDERING,
        task_mode="execute",
        presentation="map",
        location_mode="target",
        capability_queries=["basemap", "location map view"],
    )
    state = _state()
    state.route = route
    state.location_refs["great barrier reef, australia"] = ResolvedLocation(
        label="Great Barrier Reef, Australia",
        latitude=-16.35,
        longitude=145.9,
        confidence=0.87,
        location_type="reef",
    )
    state.tool_results.append(
        ToolResult(
            call_id="resolve-current",
            tool_name="resolve_geospatial_location",
            status="success",
            summary="Resolved Great Barrier Reef, Australia.",
            data={"target_id": "great barrier reef, australia"},
            metadata=ToolExecutionMetadata(duration_ms=0),
        )
    )

    async def run_server_calls(_request: Any, calls: Any) -> list[ToolResult]:
        if not calls:
            return []
        assert [call.name for call in calls] == ["apply_map_plan"]
        state.prepared_map_session = object()  # type: ignore[assignment]
        return [
            ToolResult(
                call_id="apply-map",
                tool_name="apply_map_plan",
                status="success",
                summary="A map candidate was prepared.",
                metadata=ToolExecutionMetadata(duration_ms=0),
            )
        ]

    monkeypatch.setattr(loop, "_run_server_calls", run_server_calls)
    outcome = await loop.run(
        AgentLoopRequest(
            provider="fake",
            model="fake-model",
            state=state,
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
        )
    )

    assert outcome.stopped_reason == "awaiting_render"
    assert outcome.final_text == "The map is ready."


###############################################################################
@pytest.mark.asyncio
async def test_location_only_map_recovery_runs_after_a_location_tool_result(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = FakeProvider(
        [
            LLMResult(
                content="",
                tool_calls=[
                    LLMToolCall(
                        id="lookup-1",
                        name="test_tool",
                        arguments={},
                    )
                ],
            )
        ]
    )
    loop = _loop(provider)
    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.MAP_RENDERING,
        task_mode="execute",
        presentation="map",
        location_mode="target",
        capability_queries=["location map"],
    )
    state.location_refs["florence, tuscany, italy"] = ResolvedLocation(
        label="Florence, Tuscany, Italy",
        latitude=43.7698,
        longitude=11.2556,
        confidence=0.84,
        source="test",
    )
    state.completion_contract = CompletionContract(
        operation="map",
        requirements=["location_resolved", "map_candidate_prepared"],
        map_preparation_required=True,
        render_verification_required=True,
    )

    monkeypatch.setattr(
        loop.tool_registry,
        "expose",
        lambda _state: [
            LLMToolDefinition(
                name="test_tool",
                description="test",
                parameters_json_schema={"type": "object"},
            )
        ],
    )

    async def execute_tool(*args: Any, **kwargs: Any) -> list[ToolResult]:
        return [
            ToolResult(
                call_id="lookup-1",
                tool_name="test_tool",
                status="success",
                summary="location resolved",
                metadata=ToolExecutionMetadata(duration_ms=0),
            )
        ]

    monkeypatch.setattr(loop, "_execute_calls", execute_tool)

    async def run_server_calls(_request: Any, calls: Any) -> list[ToolResult]:
        if not calls:
            return []
        assert [call.name for call in calls] == ["apply_map_plan"]
        state.prepared_map_session = object()  # type: ignore[assignment]
        return [
            ToolResult(
                call_id="recovery-1",
                tool_name="apply_map_plan",
                status="success",
                summary="map candidate prepared",
                metadata=ToolExecutionMetadata(duration_ms=0),
            )
        ]

    monkeypatch.setattr(loop, "_run_server_calls", run_server_calls)
    outcome = await loop.run(
        AgentLoopRequest(
            provider="fake",
            model="fake-model",
            state=state,
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
        )
    )

    assert outcome.stopped_reason == "awaiting_render", (
        outcome.final_text,
        outcome.failure_category,
        outcome.failure_detail,
    )
    assert outcome.state.prepared_map_session is not None


###############################################################################
def test_location_only_map_recovery_uses_the_current_location_result() -> None:
    state = _state()
    route = CapabilityRoute(
        primary_domain=CapabilityDomain.MAP_RENDERING,
        task_mode="execute",
        presentation="map",
        location_mode="target",
        capability_queries=["basemap", "map rendering"],
    )
    compile_native_goal(state, route)
    state.location_refs["paris, france"] = ResolvedLocation(
        label="Paris, France",
        latitude=48.8566,
        longitude=2.3522,
        confidence=0.9,
        location_type="city",
    )
    state.location_refs["kolkata, india"] = ResolvedLocation(
        label="Kolkata, West Bengal, India",
        latitude=22.5726,
        longitude=88.3639,
        confidence=0.9,
        location_type="city",
    )
    state.tool_results.append(
        ToolResult(
            call_id="resolve-current",
            tool_name="resolve_geospatial_location",
            status="success",
            summary="Resolved Kolkata, West Bengal, India.",
            data={"target_id": "kolkata, india"},
            metadata=ToolExecutionMetadata(duration_ms=0),
        )
    )

    assert needs_location_only_map_recovery(state, route)
    assert location_only_map_recovery_ref(state) == "kolkata, india"


###############################################################################
def test_location_only_map_recovery_can_reuse_one_close_current_route_ref() -> None:
    state = _state()
    route = CapabilityRoute(
        primary_domain=CapabilityDomain.MAP_RENDERING,
        task_mode="execute",
        presentation="map",
        location_mode="target",
        capability_queries=["geocode place name", "basemap"],
        target_refs=["Kolkatta, India"],
    )
    compile_native_goal(state, route)
    state.location_refs["paris, france"] = ResolvedLocation(
        label="Paris, France",
        latitude=48.8566,
        longitude=2.3522,
        confidence=0.9,
        location_type="city",
    )
    state.location_refs["kolkata, india"] = ResolvedLocation(
        label="Kolkata, West Bengal, India",
        latitude=22.5726,
        longitude=88.3639,
        confidence=0.9,
        location_type="city",
    )

    assert location_only_map_recovery_ref(state, route) == "kolkata, india"


###############################################################################
def test_hydrated_parent_location_never_satisfies_an_unresolved_landmark() -> None:
    state = _state()
    route = CapabilityRoute(
        primary_domain=CapabilityDomain.MAP_RENDERING,
        task_mode="execute",
        presentation="map",
        location_mode="target",
        capability_queries=["place search", "map viewport"],
        target_refs=["Brandenburg Gate, Berlin, Germany"],
    )
    state.route = route
    compile_native_goal(state, route)
    state.location_refs["berlin"] = ResolvedLocation(
        label="Berlin, Germany",
        latitude=52.52,
        longitude=13.4,
        confidence=0.9,
        location_type="city",
    )
    state.tool_results.append(
        ToolResult(
            call_id="resolve-gate",
            tool_name="resolve_geospatial_location",
            status="failed",
            summary="Ambiguous landmark.",
            metadata=ToolExecutionMetadata(duration_ms=0),
        )
    )

    assert location_only_map_recovery_ref(state, route) is None
    assert not needs_location_only_map_recovery(state, route)
    # Stored completion and answer agree: the target is unmet and named.
    assert "location_resolved" in pending_native_requirements(state)
    disclosed = limitation_disclosure(state, "Berlin is shown.")
    assert "Brandenburg Gate, Berlin, Germany" in disclosed


###############################################################################
@pytest.mark.asyncio
async def test_model_budget_exhaustion_has_a_distinct_terminal_reason() -> None:
    provider = FakeProvider([_route_call()])
    outcome = await _loop(provider).run(
        AgentLoopRequest(
            provider="fake",
            model="fake-model",
            state=_state(),
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
            max_model_calls=1,
        )
    )

    assert outcome.stopped_reason == "model_budget_exhausted"
    assert outcome.state.termination_reason == "model_budget_exhausted"
    assert outcome.state.model_calls == 1
    assert outcome.state.transitions == 1


###############################################################################
@pytest.mark.asyncio
async def test_transition_budget_exhaustion_has_a_distinct_terminal_reason() -> None:
    provider = FakeProvider([_route_call()])
    outcome = await _loop(provider).run(
        AgentLoopRequest(
            provider="fake",
            model="fake-model",
            state=_state(),
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
            max_state_transitions=1,
        )
    )

    assert outcome.stopped_reason == "transition_budget_exhausted"
    assert outcome.state.termination_reason == "transition_budget_exhausted"
    assert outcome.state.transitions == 1


###############################################################################
@pytest.mark.asyncio
async def test_native_calls_use_the_conversation_as_provider_session() -> None:
    provider = FakeProvider([LLMResult(content="ready")])
    loop = _loop(provider)
    state = _state()
    request = AgentLoopRequest(
        provider="opencode-go",
        model="deepseek-v4-flash",
        state=state,
        budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
    )

    await loop.model_client.call(
        request,
        provider,  # type: ignore[arg-type]
        [],
        [],
        tool_choice="none",
    )

    captured = provider.requests[0]["request"]
    assert captured.provider_session_id == state.conversation_id


###############################################################################
@pytest.mark.asyncio
async def test_a_call_lost_to_an_unexpected_error_still_reports_its_tokens() -> None:
    class _DroppedOnce(FakeProvider):
        async def achat(self, request: Any, **kwargs: Any) -> LLMResult:
            if not self.requests:
                self.requests.append({"request": request, "kwargs": kwargs})
                raise ConnectionError("connection reset")
            return await super().achat(request, **kwargs)

    provider = _DroppedOnce([LLMResult(content="ready")])
    request = AgentLoopRequest(
        provider="fake",
        model="fake-model",
        state=_state(),
        budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
    )

    await _loop(provider).model_client.call(
        request,
        provider,  # type: ignore[arg-type]
        [{"role": "user", "content": "hello"}],
        [],
        tool_choice="none",
    )

    assert request.state.model_calls == 2
    assert [item["attempt"] for item in request.state.context_usage_trace] == [1, 2]


###############################################################################
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("budget_seconds", "failures", "expected_sleeps", "expected_calls"),
    # One 429 waits its Retry-After; sustained throttling backs off past the
    # generic attempt limit; a wait beyond the budget fails at once.
    [(30, 1, [2.0], 2), (120, 4, [2.0, 4.0, 8.0, 16.0], 5), (1, 1, [], 1)],
)
async def test_model_retry_honors_provider_retry_after_within_budget(
    monkeypatch: pytest.MonkeyPatch,
    budget_seconds: float,
    failures: int,
    expected_sleeps: list[float],
    expected_calls: int,
) -> None:
    sleeps: list[float] = []

    async def _sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr("server.services.agent.model_client.asyncio.sleep", _sleep)

    ###############################################################################
    class _RateLimitedProvider(FakeProvider):
        provider_name = "opencode-go"

        # -------------------------------------------------------------------------
        def __init__(self) -> None:
            super().__init__([LLMResult(content="ready")])

        # -------------------------------------------------------------------------
        async def achat(self, request: Any, **kwargs: Any) -> LLMResult:
            self.requests.append({"request": request, "kwargs": kwargs})
            if len(self.requests) <= failures:
                raise LLMProviderRequestError(
                    provider="opencode-go",
                    model="deepseek-v4-flash",
                    stage="model_call",
                    code="provider_rate_limited",
                    http_status=429,
                    retryable=True,
                    retry_after_seconds=2.0,
                )
            return LLMResult(content="ready")

    provider = _RateLimitedProvider()
    request = AgentLoopRequest(
        provider="opencode-go",
        model="deepseek-v4-flash",
        state=_state(),
        budget=AgentExecutionBudget(
            total_seconds=budget_seconds, hard_max_seconds=budget_seconds
        ),
    )
    loop = _loop(provider, transport_policy=LLMTransportPolicy(max_attempts=2))

    call = loop.model_client.call(request, provider, [], [], tool_choice="none")
    if not expected_sleeps:
        with pytest.raises(LLMProviderRequestError):
            await call
    else:
        assert (await call).content == "ready"
    assert sleeps == expected_sleeps
    assert len(provider.requests) == expected_calls


###############################################################################
@pytest.mark.asyncio
async def test_model_retry_uses_same_provider_and_records_safe_transport_trace() -> (
    None
):

    ###############################################################################
    class _RetryingProvider(FakeProvider):
        provider_name = "opencode-go"
        base_url = "https://opencode.example/v1"

        # -------------------------------------------------------------------------
        def __init__(self) -> None:
            super().__init__([LLMResult(content="ready")])

        # -------------------------------------------------------------------------
        def protocol_for_model(self, _model: str) -> str:
            return "openai-chat-completions"

        # -------------------------------------------------------------------------
        async def achat(self, request: Any, **kwargs: Any) -> LLMResult:
            self.requests.append({"request": request, "kwargs": kwargs})
            if len(self.requests) == 1:
                raise LLMProviderRequestError(
                    provider="opencode-go",
                    model="deepseek-v4-flash",
                    stage="model_call",
                    code="provider_request_failed",
                    retryable=True,
                    diagnostics={"exception_type": "ConnectError"},
                )
            return self.results.popleft()

    provider = _RetryingProvider()
    request = AgentLoopRequest(
        provider="opencode-go",
        model="deepseek-v4-flash",
        state=_state(),
        budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
    )

    result = await _loop(
        provider,
        transport_policy=LLMTransportPolicy(
            max_attempts=2,
            retry_backoff_base_seconds=0.0,
            retry_backoff_max_seconds=0.0,
        ),
    ).model_client.call(
        request,
        provider,
        [],
        [],
        tool_choice="none",
    )

    assert result.content == "ready"
    assert len(provider.requests) == 2
    failure = next(
        item for item in request.state.model_trace if item.get("status") == "failed"
    )
    assert failure["provider"] == "opencode-go"
    assert failure["model"] == "deepseek-v4-flash"
    assert failure["protocol"] == "openai-chat-completions"
    assert failure["endpoint_host"] == "opencode.example"
    assert failure["exception_class"] == "ConnectError"
    assert failure["retryable"] is True


###############################################################################
@pytest.mark.asyncio
async def test_native_model_context_usage_is_recorded_and_emitted() -> None:
    usage = {
        "estimated_input_tokens": 120,
        "reported_input_tokens": 110,
        "reported_output_tokens": 18,
        "model_context_limit": 4096,
        "context_metadata_authority": "provider",
        "compaction_applied": True,
    }
    provider = FakeProvider([LLMResult(content="ready", context_usage=usage)])
    budget = AgentExecutionBudget(total_seconds=10, hard_max_seconds=10)
    emitted: list[dict[str, Any]] = []
    request = AgentLoopRequest(
        provider="fake",
        model="fake-model",
        state=_state(),
        budget=budget,
        context_usage_callback=emitted.append,
    )

    await _loop(provider).model_client.call(
        request,
        provider,  # type: ignore[arg-type]
        [],
        [],
        tool_choice="none",
    )

    assert emitted[0]["reported_input_tokens"] == 110
    assert emitted[0]["reported_output_tokens"] == 18
    assert emitted[0]["model_context_limit"] == 4096
    assert emitted[0]["context_metadata_authority"] == "provider"
    assert budget.context_allocations[0]["model_context_limit"] == 4096
    assert budget.context_allocations[0]["reported_input_tokens"] == 110
    assert request.state.context_usage_trace[0]["reported_input_tokens"] == 110
    assert request.state.model_trace[0]["status"] == "observed"


###############################################################################
@pytest.mark.asyncio
async def test_run_control_stops_before_a_superseded_model_result_is_applied() -> None:
    provider = FakeProvider(
        [
            _route_call(),
            LLMResult(
                content="",
                tool_calls=[LLMToolCall(id="call-1", name="test_tool", arguments={})],
            ),
        ]
    )

    def check() -> str | None:
        return "superseded" if len(provider.requests) >= 2 else None

    outcome = await _loop(provider).run(
        AgentLoopRequest(
            provider="fake",
            model="fake-model",
            state=_state(),
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
            run_state_check=check,
        )
    )

    assert outcome.stopped_reason == "superseded"
    assert outcome.state.tool_calls == 0
    assert outcome.state.termination_reason == "superseded"


###############################################################################
@pytest.mark.asyncio
async def test_run_control_stops_cancelled_request_before_provider_call() -> None:
    provider = FakeProvider([_route_call()])
    outcome = await _loop(provider).run(
        AgentLoopRequest(
            provider="fake",
            model="fake-model",
            state=_state(),
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
            run_state_check=lambda: "cancelled",
        )
    )

    assert outcome.stopped_reason == "cancelled"
    assert provider.requests == []


###############################################################################
@pytest.mark.asyncio
async def test_iteration_limit_above_former_ceiling_is_not_clamped() -> None:
    state = _state()
    await _loop(FakeProvider([_route_call()])).run(
        AgentLoopRequest(
            provider="fake",
            model="fake-model",
            state=state,
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
            max_iterations=150,
            run_state_check=lambda: "cancelled",
        )
    )

    assert state.max_iterations == 150
    assert state.task_state["max_iterations"] == 150


###############################################################################
@pytest.mark.asyncio
async def test_loop_preserves_malformed_tool_call_as_failure() -> None:
    provider = FakeProvider(
        [
            _route_call(),
            LLMResult(
                content="",
                tool_calls=[
                    LLMToolCall(
                        id="call-1",
                        name="test_tool",
                        arguments=None,
                        parse_error="invalid_json",
                    )
                ],
            ),
        ]
    )
    outcome = await _loop(provider).run(
        AgentLoopRequest(
            provider="fake",
            model="fake-model",
            state=_state(),
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
            max_iterations=1,
        )
    )

    assert outcome.tool_results[0].error is not None
    assert outcome.tool_results[0].error.error_type == "malformed_call"


###############################################################################
@pytest.mark.asyncio
async def test_successful_tool_is_followed_by_one_final_model_step() -> None:
    provider = FakeProvider(
        [
            _text_route_call(),
            LLMResult(
                content="",
                tool_calls=[
                    LLMToolCall(
                        id="call-1",
                        name="test_tool",
                        arguments={},
                    )
                ],
            ),
            LLMResult(content="The tool result is complete."),
        ]
    )
    outcome = await _loop(provider).run(
        AgentLoopRequest(
            provider="fake",
            model="fake-model",
            state=_state(),
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
        )
    )

    assert outcome.stopped_reason == "goal_satisfied"
    assert outcome.final_text == "The tool result is complete."
    assert len(provider.requests) == 3
    assert outcome.state.tool_calls == 1
    assistant_message = next(
        item
        for item in provider.requests[2]["request"].messages
        if item.get("tool_calls")
    )
    assert assistant_message["tool_calls"][0]["name"] == "test_tool"
    assert assistant_message["tool_calls"][0]["arguments"] == {}


###############################################################################
@pytest.mark.asyncio
async def test_a_source_question_is_not_answered_by_resolving_its_place() -> None:
    route_call = _route_call()
    route_call.tool_calls[0].arguments.update(
        primary_domain="provider_discovery",
        capability_queries=["gtfs transit feeds"],
        location_mode="target",
        target_refs=["Denmark"],
    )
    step = LLMResult(
        content="",
        tool_calls=[LLMToolCall(id="call-1", name="test_tool", arguments={})],
    )
    provider = FakeProvider(
        [route_call, step, LLMResult(content="Denmark publishes two feeds.")]
    )
    state = _state()
    state.user_message = "Which GTFS transit feeds are published for Denmark?"
    state.location_refs["denmark"] = ResolvedLocation(
        label="Denmark", latitude=55.67, longitude=10.33
    )

    outcome = await _loop(provider).run(
        AgentLoopRequest(
            provider="fake",
            model="fake-model",
            state=state,
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
        )
    )

    assert outcome.state.completion_requirements == ["location_resolved"]
    assert outcome.final_text == "Denmark publishes two feeds."
    # Every model call after routing still had tools to look for a source with.
    assert all(item["request"].tools for item in provider.requests[1:])


###############################################################################
@pytest.mark.asyncio
async def test_an_empty_final_answer_gets_one_correction_then_an_honest_fallback() -> (
    None
):
    corrected = FakeProvider(
        [LLMResult(content=""), LLMResult(content="Vienna is warmer.")]
    )
    request = AgentLoopRequest(
        provider="fake",
        model="fake-model",
        state=_state(),
        budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
    )
    answer = await _loop(corrected)._finalize_completed_request(  # pyright: ignore[reportPrivateUsage]
        request, corrected, []
    )
    assert answer == "Vienna is warmer."
    assert len(corrected.requests) == 2

    silent = FakeProvider(
        [LLMResult(content=""), LLMResult(content=""), LLMResult(content="unused")]
    )
    request = AgentLoopRequest(
        provider="fake",
        model="fake-model",
        state=_state(),
        budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
    )
    answer = await _loop(silent)._finalize_completed_request(  # pyright: ignore[reportPrivateUsage]
        request, silent, []
    )
    assert len(silent.requests) == 2
    assert "finished" not in answer


###############################################################################
@pytest.mark.asyncio
async def test_model_cap_exhaustion_summarizes_gathered_evidence() -> None:
    provider = FakeProvider(
        [
            _text_route_call(),
            LLMResult(
                content="",
                tool_calls=[LLMToolCall(id="call-1", name="test_tool", arguments={})],
            ),
            LLMResult(content="Grounded answer from the tool result."),
        ]
    )
    outcome = await _loop(provider).run(
        AgentLoopRequest(
            provider="fake",
            model="fake-model",
            state=_state(),
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
            max_model_calls=2,
        )
    )

    assert outcome.stopped_reason == "model_budget_exhausted"
    assert outcome.final_text.startswith("Grounded answer from the tool result.")
    assert "model-call limit was reached" in outcome.final_text
    assert len(provider.requests) == 3


###############################################################################
def _exhausted_weather_request(provider: FakeProvider) -> AgentLoopRequest:
    state = _state()
    state.tool_results.append(
        ToolResult(
            call_id="weather-1",
            tool_name="execute_geospatial_capability",
            status="success",
            summary="Rome, Italy: 27.3 °C, humidity 62%.",
            metadata=ToolExecutionMetadata(duration_ms=0, provider_id="open_meteo"),
        )
    )
    request = AgentLoopRequest(
        provider="fake",
        model="fake-model",
        state=state,
        budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
        max_model_calls=1,
    )
    request.budget.configure_limits(max_model_calls=1)
    request.budget.record_model_call()
    state.model_calls = 1
    return request


###############################################################################
@pytest.mark.asyncio
async def test_completed_request_uses_the_reserved_terminal_call_at_the_model_cap() -> (
    None
):
    provider = FakeProvider([LLMResult(content="Rome is 27.3 °C right now.")])
    request = _exhausted_weather_request(provider)

    answer = await _loop(provider)._finalize_completed_request(  # pyright: ignore[reportPrivateUsage]
        request,
        provider,
        [],
    )

    assert answer == "Rome is 27.3 °C right now."
    assert len(provider.requests) == 1
    assert request.budget.terminal_reserve_used


###############################################################################
@pytest.mark.asyncio
async def test_completed_request_stores_the_deterministic_text_when_the_answer_overclaims(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = FakeProvider(
        [LLMResult(content="Everything was fully completed for Rome.")]
    )
    request = _exhausted_weather_request(provider)
    monkeypatch.setattr(
        "server.services.agent.answer_text.pending_native_requirements",
        lambda state: ["required_data_retrieved"],
    )
    events = []

    async def trace(event) -> None:  # noqa: ANN001
        events.append(event)

    request = replace(request, trace_callback=trace)

    answer = await _loop(provider)._finalize_completed_request(  # pyright: ignore[reportPrivateUsage]
        request,
        provider,
        [],
    )

    assert answer.startswith("Results gathered so far:")
    assert "fully completed" not in answer
    replaced = [e for e in events if e.payload.get("outcome") == "answer_replaced"]
    assert replaced and replaced[0].payload["final_answer_violations"]
    assert (
        replaced[0].payload["rejected_answer"]
        == "Everything was fully completed for Rome."
    )


###############################################################################
@pytest.mark.asyncio
async def test_completed_request_lists_gathered_evidence_when_synthesis_fails() -> None:
    provider = FakeProvider([])
    request = _exhausted_weather_request(provider)

    answer = await _loop(provider)._finalize_completed_request(  # pyright: ignore[reportPrivateUsage]
        request,
        provider,
        [],
    )

    assert answer.startswith("Results gathered so far:")
    assert "Rome, Italy: 27.3 °C" in answer
    assert "(source: open_meteo)" in answer


###############################################################################
@pytest.mark.asyncio
async def test_fallback_answer_names_sources_that_need_a_credential() -> None:
    provider = FakeProvider([])
    request = _exhausted_weather_request(provider)
    discovery = request.state.tool_results[0].model_copy(
        update={
            "call_id": "call-discovery",
            "tool_name": "discover_geospatial_capabilities",
            "status": "valid_empty",
            "summary": "Matching but unavailable.",
            "data": {
                "diagnostics": {
                    "unavailable": [
                        {
                            "capability_id": "tomtom_traffic_flow",
                            "reason": "Configure provider credentials in Settings.",
                        }
                    ]
                }
            },
        }
    )
    request.state.tool_results[:] = [discovery]

    answer = await _loop(provider)._finalize_completed_request(  # pyright: ignore[reportPrivateUsage]
        request,
        provider,
        [],
    )

    assert "TomTom Traffic Flow: Configure provider credentials in Settings." in answer
    assert "tomtom_traffic_flow" not in answer


###############################################################################
@pytest.mark.asyncio
async def test_hydrated_context_is_rebuilt_with_the_latest_observation() -> None:
    provider = FakeProvider(
        [
            LLMResult(
                content="",
                tool_calls=[
                    LLMToolCall(
                        id="route-1",
                        name="route_request",
                        arguments={
                            "primary_domain": "map_rendering",
                            "task_mode": "execute",
                            "presentation": "text",
                            "location_mode": "none",
                            "capability_queries": ["hospitals"],
                        },
                    )
                ],
            ),
            LLMResult(
                content="",
                tool_calls=[LLMToolCall(id="call-1", name="test_tool", arguments={})],
            ),
            LLMResult(content="The tool result is complete."),
        ]
    )
    state = _state()
    state.recent_messages = [{"role": "assistant", "content": "Earlier context."}]
    state.task_state = {"task": "find hospitals"}
    state.active_directives = [
        {"directive_id": "d1", "normalized_text": "Use verified sources."}
    ]
    state.summary = {"turn_facts": [{"content": "Lugano"}]}

    outcome = await _loop(provider).run(
        AgentLoopRequest(
            provider="fake",
            model="fake-model",
            state=state,
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
        )
    )

    assert outcome.stopped_reason == "goal_satisfied"
    latest_request = provider.requests[2]["request"]
    canonical_context = next(
        message["content"]
        for message in latest_request.messages
        if "CANONICAL_NATIVE_CONTEXT" in message.get("content", "")
    )
    # The latest observation is model-visible exactly once: through its
    # protocol tool message, not again in the canonical or working state.
    assert "tool completed" not in canonical_context
    visible = [
        message
        for message in latest_request.messages
        if "tool completed" in str(message.get("content", ""))
    ]
    assert [message.get("role") for message in visible] == ["tool"]
    assert any(
        message.get("content") == "Earlier context."
        for message in latest_request.messages
    )


###############################################################################
def test_tool_observation_preserves_bounded_result_data() -> None:
    result = ToolResult(
        call_id="call-1",
        tool_name="discover_geospatial_capabilities",
        status="success",
        summary="Found 1 eligible capability.",
        data={
            "capabilities": [
                {
                    "id": "rainfall",
                    "name": "Rainfall",
                    "description": "Current rainfall observations.",
                    "provider": "weather",
                }
            ],
            "next_cursor": "1",
        },
        metadata=ToolExecutionMetadata(duration_ms=3),
    )

    message = tool_result_messages(
        [LLMToolCall(id="call-1", name=result.tool_name, arguments={})],
        [result],
    )[0]
    observation = json.loads(message["content"])

    assert observation["status"] == "success"
    assert observation["result"]["capabilities"][0]["id"] == "rainfall"
    assert observation["pagination"]["next_cursor"] == "1"


###############################################################################
def test_capability_description_observation_preserves_contract_and_schema() -> None:
    result = ToolResult(
        call_id="call-1",
        tool_name="describe_geospatial_capability",
        status="success",
        summary="Described rainfall.",
        data={
            "capability_id": "rainfall",
            "manifest": {
                "id": "rainfall",
                "name": "Rainfall",
                "provider": "weather",
                "description": "Rainfall observations.",
            },
            "argument_schema": {
                "type": "object",
                "required": ["location"],
                "properties": {"location": {"type": "string"}},
            },
            "execution_contract": {
                "supported_operations": ["show", "forecast"],
                "required_inputs": ["location"],
            },
        },
        metadata=ToolExecutionMetadata(duration_ms=3),
    )

    message = tool_result_messages(
        [LLMToolCall(id="call-1", name=result.tool_name, arguments={})],
        [result],
    )[0]
    observation = json.loads(message["content"])

    assert observation["result"]["capability_id"] == "rainfall"
    assert observation["result"]["argument_schema"]["required"] == ["location"]
    assert observation["result"]["execution_contract"]["supported_operations"] == [
        "show",
        "forecast",
    ]


###############################################################################
def test_trimmed_tool_results_stay_visible_through_canonical_context() -> None:
    state = _state()
    state.tool_results = [
        ToolResult(
            call_id=call_id,
            tool_name="test_tool",
            status="success",
            summary=f"{call_id} observation",
            metadata=ToolExecutionMetadata(duration_ms=0),
        )
        for call_id in ("trimmed", "retained")
    ]
    protocol = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "retained",
                    "type": "function",
                    "function": {"name": "test_tool", "arguments": "{}"},
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "retained",
            "name": "test_tool",
            "content": "retained observation",
        },
    ]
    request = AgentLoopRequest(
        provider="fake",
        model="fake-model",
        state=state,
        budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
    )

    messages = model_context_messages(request, protocol)

    canonical = next(
        message["content"]
        for message in messages
        if "CANONICAL_NATIVE_CONTEXT" in str(message.get("content", ""))
    )
    assert "trimmed observation" in canonical
    assert "retained observation" not in canonical
    working = json.loads(working_state_message(state, 4096))
    assert "tool_results" not in working and "render_observations" not in working


###############################################################################
def test_working_state_remains_valid_json_when_compacted() -> None:
    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.DATA_RETRIEVAL,
        task_mode="execute",
        presentation="text",
        location_mode="none",
    )
    state.tool_results = [
        ToolResult(
            call_id="call-1",
            tool_name="test_tool",
            status="success",
            summary="x" * 10_000,
            metadata=ToolExecutionMetadata(duration_ms=0),
        )
    ]

    working = working_state_message(state, 256)

    payload = json.loads(working)
    assert payload["phase"] == state.phase.value
    assert payload["requirements"] == []


###############################################################################
@pytest.mark.parametrize("limit", [256, 4096])
def test_working_state_states_the_request_once(limit: int) -> None:
    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.DATA_RETRIEVAL,
        task_mode="execute",
        presentation="text",
        location_mode="target",
        capability_queries=["rainfall"],
        target_refs=["Lugano"],
        target_types={"Lugano": "city"},
        temporal_scope=AgentTemporalScope(mode="historical", granularity="week"),
        filters={"minimum_mm": 5},
    )
    compile_native_goal(state, state.route)
    state.capability_ids = [f"source_{index}" for index in range(40)]

    payload = json.loads(working_state_message(state, limit))

    # Fields the request left unset, and the goal derived from the route, say
    # nothing the model has not already been told.
    assert payload["route"] == {
        "primary_domain": "data_retrieval",
        "task_mode": "execute",
        "presentation": "text",
        "location_mode": "target",
        "capability_queries": ["rainfall"],
        "target_refs": ["Lugano"],
        "temporal_scope": {"mode": "historical", "granularity": "week"},
        "filters": {"minimum_mm": 5},
    }
    assert payload["requirements"] == [
        "location_resolved",
        "required_data_retrieved",
        "temporal_scope_applied",
    ]
    assert len(payload["capability_ids"]) == (12 if limit == 256 else 40)


###############################################################################
def test_responses_protocol_items_are_retained_for_the_next_model_turn() -> None:
    result = LLMResult(
        content="",
        raw={
            "output": [
                {"type": "reasoning", "id": "reasoning-1"},
                {
                    "type": "function_call",
                    "call_id": "call-1",
                    "name": "test_tool",
                    "arguments": "{}",
                },
            ]
        },
        tool_calls=[LLMToolCall(id="call-1", name="test_tool", arguments={})],
    )

    messages = assistant_and_tool_messages(result)

    assert [item["type"] for item in messages] == ["reasoning", "function_call"]


###############################################################################
@pytest.mark.asyncio
async def test_successful_duplicate_call_replays_without_external_tool_execution() -> (
    None
):
    provider = FakeProvider(
        [
            _text_route_call(),
            LLMResult(
                content="",
                tool_calls=[LLMToolCall(id="call-1", name="test_tool", arguments={})],
            ),
            LLMResult(
                content="",
                tool_calls=[LLMToolCall(id="call-2", name="test_tool", arguments={})],
            ),
            LLMResult(content="Duplicate handled."),
        ]
    )
    outcome = await _loop(provider).run(
        AgentLoopRequest(
            provider="fake",
            model="fake-model",
            state=_state(),
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
        )
    )

    assert outcome.final_text == "Duplicate handled."
    assert outcome.state.tool_calls == 1
    assert len(outcome.tool_results) == 2


###############################################################################
class RetryThenUnexpectedProvider:
    # -------------------------------------------------------------------------
    def __init__(self) -> None:
        self.calls = 0

    # -------------------------------------------------------------------------
    async def achat(self, request: Any, **kwargs: Any) -> LLMResult:
        self.calls += 1
        if self.calls == 1:
            raise LLMProviderRequestError(
                provider="fake",
                model="fake-model",
                stage="chat",
                code="temporary_failure",
                retryable=True,
            )
        raise AssertionError("The model retry exceeded the run deadline.")


###############################################################################
@pytest.mark.asyncio
async def test_model_retry_cannot_restart_after_run_deadline() -> None:
    provider = RetryThenUnexpectedProvider()
    loop = _loop(provider)  # type: ignore[arg-type]
    request = AgentLoopRequest(
        provider="fake",
        model="fake-model",
        state=_state(),
        budget=AgentExecutionBudget(total_seconds=0.03, hard_max_seconds=0.03),
    )

    with pytest.raises(TimeoutError):
        await loop.model_client.call(
            request,
            provider,  # type: ignore[arg-type]
            [],
            [],
            tool_choice="none",
        )

    assert provider.calls == 1


###############################################################################
@pytest.mark.asyncio
async def test_map_route_text_cannot_stop_before_a_map_candidate_exists() -> None:
    provider = FakeProvider(
        [
            LLMResult(
                content="",
                tool_calls=[
                    LLMToolCall(
                        id="route-map",
                        name="route_request",
                        arguments={
                            "primary_domain": "map_rendering",
                            "task_mode": "execute",
                            "presentation": "map",
                            "location_mode": "none",
                            "capability_queries": ["basemap"],
                        },
                    )
                ],
            ),
            LLMResult(content="I prepared the map."),
        ]
    )
    outcome = await _loop(provider).run(
        AgentLoopRequest(
            provider="fake",
            model="fake-model",
            state=_state(),
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
        )
    )

    assert outcome.stopped_reason == "failed"
    assert outcome.failure_category == "model_capability"


###############################################################################
@pytest.mark.asyncio
async def test_exhausted_model_transport_retries_name_a_model_service_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = _loop(FakeProvider([]))

    async def unreachable(*args: Any, **kwargs: Any) -> Any:
        raise LLMProviderRequestError(
            provider="fake",
            model="fake-model",
            stage="model_call",
            code="provider_request_failed",
            retryable=True,
        )

    monkeypatch.setattr(RouteControl, "route", unreachable)
    outcome = await loop.run(
        AgentLoopRequest(
            provider="fake",
            model="fake-model",
            state=_state(),
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
        )
    )

    assert outcome.stopped_reason == "failed"
    assert "model-service outage" in (outcome.failure_detail or "")
    assert "map-data failure" in (outcome.failure_detail or "")


###############################################################################
@pytest.mark.asyncio
async def test_a_model_call_past_its_time_limit_is_not_called_an_outage() -> None:
    class _SlowProvider(FakeProvider):
        async def achat(self, request: Any, **kwargs: Any) -> LLMResult:
            await asyncio.sleep(5)
            return await super().achat(request, **kwargs)

    outcome = await _loop(_SlowProvider([])).run(
        AgentLoopRequest(
            provider="fake",
            model="fake-model",
            state=_state(),
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
            max_model_call_seconds=0.2,
        )
    )

    detail = outcome.failure_detail or ""
    assert outcome.stopped_reason == "failed"
    # The service answered; the model did not finish in time.
    assert "did not finish a response within 0.2 seconds" in detail
    assert "outage" not in detail


###############################################################################
@pytest.mark.asyncio
async def test_unexpected_loop_exception_is_an_internal_error_not_a_provider_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    loop = _loop(FakeProvider([]))

    async def defective_route(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("internal defect")

    monkeypatch.setattr(RouteControl, "route", defective_route)
    outcome = await loop.run(
        AgentLoopRequest(
            provider="fake",
            model="fake-model",
            state=_state(),
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
        )
    )

    assert outcome.stopped_reason == "failed"
    assert outcome.failure_category == "internal_error"


###############################################################################
@pytest.mark.parametrize(
    "coverage,observed,expected",
    [
        ({"spatial_scope_satisfied": False}, "2026-09-01T00:00:00Z", False),
        ({"spatial_scope_satisfied": True}, "2026-08-01T00:00:00Z", False),
        ({}, None, False),
        ({"spatial_scope_satisfied": True}, "2026-09-01T00:00:00Z", True),
    ],
)
def test_completion_requires_verified_scope_for_every_requested_source(
    coverage, observed, expected
) -> None:
    from server.services.agent.completion import CompletionEvaluator

    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.DATA_RETRIEVAL,
        task_mode="execute",
        presentation="text",
        location_mode="none",
        explicit_capability_ids=["first", "second"],
    )
    state.goal = AgentGoal(
        goal="Compare both sources",
        task_mode="execute",
        presentation="text",
        operation="compare",
        location_mode="none",
        temporal_scope={"reference_time_iso": "2026-09-01T00:00:00Z"},
    )
    state.completion_contract = CompletionContract(
        operation="compare",
        evidence_required=True,
        temporal_scope_required=True,
        spatial_scope_required=True,
    )

    def result(capability):
        return ToolResult(
            call_id=capability,
            tool_name="execute_geospatial_capability",
            status="success",
            summary="Provider returned 200",
            data={"feature_count": 1},
            evidence_refs=[capability],
            metadata=ToolExecutionMetadata(
                duration_ms=0,
                capability_id=capability,
                coverage=coverage,
                observation_time=observed,
            ),
        )

    state.tool_results = [result("first")]
    assert CompletionEvaluator.data_checks(state)["required_data_retrieved"] is False
    state.tool_results.append(result("second"))
    checks = CompletionEvaluator.data_checks(state)
    assert (
        checks["spatial_scope_applied"] and checks["temporal_scope_applied"]
    ) is expected
    state.tool_results.append(result("unrelated"))
    assessment = CompletionEvaluator.assess_evidence(state, state.tool_results[-1])
    assert assessment.data_relevant is False
    if not expected:
        assert CompletionEvaluator.assess_evidence(state, state.tool_results[0]).reasons


###############################################################################
@pytest.mark.parametrize(
    "second_time,second_spatial,resolved,expected",
    [
        ("2026-08-01T00:00:00Z", True, ("paris", "berlin"), False),
        ("2026-09-01T00:00:00Z", False, ("paris", "berlin"), False),
        ("2026-09-01T00:00:00Z", True, ("paris",), False),
        ("2026-09-01T00:00:00Z", True, ("paris", "berlin"), True),
    ],
)
def test_completion_requires_scope_for_every_route_target(
    second_time, second_spatial, resolved, expected
) -> None:
    from server.services.agent.completion import CompletionEvaluator

    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.DATA_RETRIEVAL,
        task_mode="execute",
        presentation="text",
        location_mode="target",
        target_refs=["paris", "berlin"],
    )
    state.goal = AgentGoal(
        goal="Weather in Paris and Berlin",
        task_mode="execute",
        presentation="text",
        operation="compare",
        location_mode="target",
        temporal_scope={"reference_time_iso": "2026-09-01T00:00:00Z"},
        obligations=[
            RequestObligation(id=f"data:{target}", kind="data", target_ids=[target])
            for target in ("paris", "berlin")
        ],
    )
    state.completion_contract = CompletionContract(
        operation="compare",
        evidence_required=True,
        temporal_scope_required=True,
        spatial_scope_required=True,
    )
    for name in resolved:
        state.location_refs[name] = ResolvedLocation(
            label=name.title(), latitude=48.0, longitude=2.0
        )

    def result(target, observed, spatial):
        return ToolResult(
            call_id=target,
            tool_name="execute_geospatial_capability",
            status="success",
            summary="ok",
            data={"feature_count": 1, "query": {"location_ref": target}},
            evidence_refs=[target],
            metadata=ToolExecutionMetadata(
                duration_ms=0,
                capability_id="weather",
                coverage={
                    "spatial_scope_satisfied": spatial,
                    "temporal_scope_satisfied": True,
                },
                observation_time=observed,
            ),
        )

    state.tool_results = [
        result("paris", "2026-09-01T00:00:00Z", True),
        result("berlin", second_time, second_spatial),
    ]
    checks = CompletionEvaluator.data_checks(state)
    assert all(checks.values()) is expected


###############################################################################
@pytest.mark.asyncio
async def test_completion_accepts_each_city_point_forecast_for_tomorrow() -> None:
    from datetime import UTC, datetime, timedelta
    from server.services.agent.completion import CompletionEvaluator
    from server.services.geospatial.providers.base import ProviderRequest
    from server.services.geospatial.providers.openmeteo import OpenMeteoProvider

    tomorrow = (datetime.now(UTC) + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )

    class Service:
        weather_base_url = "https://api.open-meteo.com/v1/forecast"

        async def get_weather_forecast(self, *, latitude, longitude, window):
            # Point forecasts stamp the current conditions with the sampling time
            # and return the hour-ending UTC hours of the requested window.
            hours = [
                {
                    "time": (window[0] + timedelta(hours=hour))
                    .replace(tzinfo=None)
                    .isoformat(timespec="minutes"),
                    "temperature_2m": 10.0,
                    "precipitation": 0.0,
                }
                for hour in range(1, 25)
            ]
            return {
                "kind": "weather_forecast",
                "latitude": latitude,
                "longitude": longitude,
                "observation_time": datetime.now(UTC).isoformat(),
                "coverage": {},
                "hourly_forecast": hours,
                "timezone": "UTC",
            }

    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.DATA_RETRIEVAL,
        task_mode="execute",
        presentation="text",
        location_mode="target",
        target_refs=["zurich", "geneva"],
    )
    state.goal = AgentGoal(
        goal="Temperature tomorrow",
        task_mode="execute",
        presentation="text",
        operation="compare",
        location_mode="target",
        temporal_scope={"reference_time_iso": tomorrow.isoformat()},
    )
    state.completion_contract = CompletionContract(
        operation="compare", evidence_required=True, temporal_scope_required=True
    )
    for name, lat in (("zurich", 47.4), ("geneva", 46.2)):
        state.location_refs[name] = ResolvedLocation(
            label=name.title(), latitude=lat, longitude=8.0
        )
        response = await OpenMeteoProvider(service=Service()).fetch(
            ProviderRequest(
                capability_id="openmeteo_weather_forecast",
                bbox=(7.9, lat - 0.1, 8.1, lat + 0.1),
                time=tomorrow,
            )
        )
        state.tool_results.append(
            ToolResult(
                call_id=name,
                tool_name="execute_geospatial_capability",
                status="success",
                summary="ok",
                data={"feature_count": 1, "query": {"location_ref": name}},
                evidence_refs=[name],
                metadata=ToolExecutionMetadata(
                    duration_ms=0,
                    capability_id="openmeteo_weather_forecast",
                    coverage=response.coverage,
                    observation_time=response.observation_time,
                ),
            )
        )
    assert CompletionEvaluator.data_checks(state)["temporal_scope_applied"] is True


###############################################################################
@pytest.mark.parametrize(
    "observed,expected",
    [
        ("2024-03-27T20:30:45+00:00", True),
        ("2024-03-31T23:00:00+00:00", True),
        ("2024-04-01T01:00:00+00:00", False),
        ("2024-02-29T23:00:00+00:00", False),
    ],
)
def test_completion_checks_date_only_range_against_aware_observation(
    observed, expected
) -> None:
    from server.services.agent.completion import CompletionEvaluator

    state = _state()
    state.goal = AgentGoal(
        goal="March quakes",
        task_mode="execute",
        presentation="map",
        operation="show",
        location_mode="none",
        temporal_scope={"start_time_iso": "2024-03-01", "end_time_iso": "2024-03-31"},
    )
    state.completion_contract = CompletionContract(
        operation="show", evidence_required=True, temporal_scope_required=True
    )
    result = ToolResult(
        call_id="usgs",
        tool_name="execute_geospatial_capability",
        status="success",
        summary="ok",
        data={"feature_count": 1},
        evidence_refs=["usgs"],
        metadata=ToolExecutionMetadata(
            duration_ms=0,
            capability_id="usgs",
            coverage={"temporal_scope_satisfied": True},
            observation_time=observed,
        ),
    )
    assessment = CompletionEvaluator.assess_evidence(state, result)
    assert assessment.temporal_scope_satisfied is expected


###############################################################################
def _vision_state(render_verified: bool = True) -> AgentRunState:
    state = _state()
    state.render_verified = render_verified
    state.render_observations = [
        RenderObservation(
            map_session_id="map-1",
            collection_revision=1,
            attempt=1,
            status="ready",
            viewport_bounds=[-73.0, 40.0, -72.0, 41.0],
        )
    ]
    return state


###############################################################################
def _vision_capture_store(run_id: str = "request-1") -> RenderCaptureStore:
    import base64

    store = RenderCaptureStore()
    store.save(
        run_id=run_id,
        map_session_id="map-1",
        collection_revision=1,
        mime_type="image/jpeg",
        image_base64=base64.b64encode(b"fake-image-bytes").decode("ascii"),
        width=640,
        height=480,
        viewport_bounds=[-73.0, 40.0, -72.0, 41.0],
    )
    return store


###############################################################################
def _image_parts(request: Any) -> list[dict[str, Any]]:
    for message in request.messages:
        content = message.get("content")
        if isinstance(content, list):
            return content
    return []


###############################################################################
@pytest.mark.asyncio
async def test_always_policy_attaches_captured_map_to_next_model_step() -> None:
    provider = VisionFakeProvider([LLMResult(content="ok")])
    store = _vision_capture_store()
    state = _vision_state()
    loop = _loop(provider, capture_store=store)
    request = AgentLoopRequest(
        provider="fake",
        model="vision-model",
        state=state,
        budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
        vision_policy="always",
        vision_max_calls=2,
    )
    await loop.model_client.step(request, provider, [], [])

    image_parts = _image_parts(provider.requests[0]["request"])
    assert image_parts and image_parts[-1]["type"] == "image"
    assert image_parts[0]["type"] == "text"
    assert state.vision_state is not None
    assert state.vision_state.attached_capture_ref == "map-1:1"
    assert state.vision_state.vision_calls == 1
    assert provider.requests[0]["request"].metadata.get("requires_vision") is True


###############################################################################
@pytest.mark.asyncio
async def test_non_vision_model_never_attaches() -> None:
    provider = VisionFakeProvider([LLMResult(content="ok")], vision=False)
    store = _vision_capture_store()
    state = _vision_state()
    loop = _loop(provider, capture_store=store)
    request = AgentLoopRequest(
        provider="fake",
        model="text-model",
        state=state,
        budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
        vision_policy="always",
        vision_max_calls=2,
    )
    await loop.model_client.step(request, provider, [], [])

    assert _image_parts(provider.requests[0]["request"]) == []
    assert state.vision_state is None


###############################################################################
@pytest.mark.parametrize("vision", [True, False])
@pytest.mark.asyncio
async def test_user_attached_image_reaches_every_model_call_or_is_declared_unviewable(
    vision: bool,
) -> None:
    import base64

    provider = VisionFakeProvider([LLMResult(content="ok")], vision=vision)
    store = RenderCaptureStore()
    attachment_id = store.save_attachment(
        conversation_id="conversation-1",
        mime_type="image/jpeg",
        image_base64=base64.b64encode(b"photo").decode("ascii"),
        width=8,
        height=8,
    )
    assert store.bind_attachment(attachment_id, "conversation-1", "request-1")
    state = _state()
    loop = _loop(provider, capture_store=store)
    request = AgentLoopRequest(
        provider="fake",
        model="m",
        state=state,
        budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
    )
    await loop.model_client.step(request, provider, [], [])

    sent = provider.requests[0]["request"]
    if vision:
        parts = _image_parts(sent)
        assert parts[-1] == {
            "type": "image",
            "mime_type": "image/jpeg",
            "data": base64.b64encode(b"photo").decode("ascii"),
        }
        assert "Image attached by the user" in parts[0]["text"]
        assert sent.metadata.get("requires_vision") is True
    else:
        assert _image_parts(sent) == []
        assert any(
            "cannot view images" in str(message.get("content"))
            for message in sent.messages
        )


###############################################################################
@pytest.mark.asyncio
async def test_on_failure_policy_attaches_only_after_a_relevant_failure() -> None:
    provider = VisionFakeProvider([LLMResult(content="ok")])
    store = _vision_capture_store()
    state = _vision_state()
    state.tool_results = [
        ToolResult(
            call_id="f1",
            tool_name="apply_map_plan",
            status="failed",
            summary="Map plan rejected",
            error=ToolExecutionError(
                error_type="semantic_validation",
                code="rejected",
                message="rejected",
                retryable=False,
                recovery="replan",
            ),
            metadata=ToolExecutionMetadata(duration_ms=0),
        )
    ]
    loop = _loop(provider, capture_store=store)
    request = AgentLoopRequest(
        provider="fake",
        model="vision-model",
        state=state,
        budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
        vision_policy="on_failure",
        vision_max_calls=2,
    )
    await loop.model_client.step(request, provider, [], [])

    assert _image_parts(provider.requests[0]["request"])[-1]["type"] == "image"
    assert state.vision_state is not None
    assert state.vision_state.vision_calls == 1


###############################################################################
@pytest.mark.asyncio
async def test_final_check_policy_skips_iteration_and_attaches_on_terminal_call() -> (
    None
):
    provider = VisionFakeProvider([LLMResult(content="ok"), LLMResult(content="ok")])
    store = _vision_capture_store()
    state = _vision_state()
    loop = _loop(provider, capture_store=store)
    request = AgentLoopRequest(
        provider="fake",
        model="vision-model",
        state=state,
        budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
        vision_policy="final_check",
        vision_max_calls=2,
    )
    await loop.model_client.step(request, provider, [], [])
    assert _image_parts(provider.requests[0]["request"]) == []
    await loop.model_client.step(
        request, provider, [], [], call_kind=TERMINAL_CALL_KIND
    )
    assert _image_parts(provider.requests[1]["request"])[-1]["type"] == "image"
    assert state.vision_state is not None
    assert state.vision_state.vision_calls == 1


###############################################################################
@pytest.mark.asyncio
async def test_missing_capture_degrades_to_non_vision_without_failing() -> None:
    provider = VisionFakeProvider([LLMResult(content="ok")])
    store = RenderCaptureStore()
    state = _vision_state()
    loop = _loop(provider, capture_store=store)
    request = AgentLoopRequest(
        provider="fake",
        model="vision-model",
        state=state,
        budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
        vision_policy="always",
        vision_max_calls=2,
    )
    await loop.model_client.step(request, provider, [], [])

    assert _image_parts(provider.requests[0]["request"]) == []
    assert state.vision_state is None


###############################################################################
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("policy", "expected"),
    [("always", ["capture_missing"]), ("on_failure", []), ("disabled", [])],
)
async def test_capture_missing_is_traced_only_when_an_image_was_wanted(
    policy: str, expected: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = VisionFakeProvider([LLMResult(content="ok")])
    state = _vision_state()
    loop = _loop(provider, capture_store=RenderCaptureStore())
    traced: list[str] = []

    async def _record(request: Any, kind: str, *args: Any) -> None:
        traced.append(kind)

    monkeypatch.setattr(
        "server.services.agent.model_client._emit_vision_trace", _record
    )
    request = AgentLoopRequest(
        provider="fake",
        model="vision-model",
        state=state,
        budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
        vision_policy=policy,
        vision_max_calls=2,
    )
    await loop.model_client.step(
        request, provider, [], [], call_kind=TERMINAL_CALL_KIND
    )

    assert traced == expected
    assert _image_parts(provider.requests[0]["request"]) == []


###############################################################################
@pytest.mark.asyncio
async def test_awaiting_render_capture_flag_is_policy_and_capability_gated() -> None:
    loop = _loop(VisionFakeProvider([]))
    state = _vision_state()

    def _request(policy: str, vision: bool | None) -> AgentLoopRequest:
        return AgentLoopRequest(
            provider="fake",
            model="vision-model",
            state=state,
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
            vision_policy=policy,
            vision_max_calls=2,
        )

    # Vision-capable provider + always policy => capture requested.
    loop.provider_factory = FakeFactory(VisionFakeProvider([]))  # type: ignore[attr-defined]
    assert (
        loop._capture_requested_for_outcome(  # pyright: ignore[reportPrivateUsage]
            _request("always", True)
        )
        is True
    )
    assert (
        loop._capture_requested_for_outcome(  # pyright: ignore[reportPrivateUsage]
            _request("disabled", True)
        )
        is False
    )
    # Unknown vision capability degrades closed.
    loop.provider_factory = FakeFactory(VisionFakeProvider([], vision=None))  # type: ignore[attr-defined]
    assert (
        loop._capture_requested_for_outcome(  # pyright: ignore[reportPrivateUsage]
            _request("always", None)
        )
        is False
    )


###############################################################################
@pytest.mark.parametrize(("profile", "model_calls"), [("simple", 10), ("complex", 7)])
def test_tool_correction_lifts_a_simple_run_to_the_complex_budget(
    profile: str, model_calls: int
) -> None:
    request = AgentLoopRequest(
        provider="fake",
        model="fake-model",
        state=_state(),
        budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=300),
        max_model_calls=10,
        max_tool_calls=20,
        max_state_transitions=64,
    )
    request.budget.promote(profile)
    request.budget.configure_limits(max_model_calls=4 if profile == "simple" else 7)

    grant_recovery_budget(request)

    assert request.budget.max_model_calls == model_calls
    if profile == "simple":
        assert request.budget.run_profile == "complex"
        assert request.budget.max_tool_calls == 20


###############################################################################
@pytest.mark.asyncio
async def test_identical_invalid_call_gets_repeat_feedback_and_ends_as_model_incapable() -> (
    None
):
    provider = FakeProvider(
        [
            LLMResult(
                content="",
                tool_calls=[
                    LLMToolCall(
                        id=f"bad-{index}",
                        name="test_tool",
                        arguments=None,
                        parse_error="bad_json",
                    )
                ],
            )
            for index in range(4)
        ]
    )
    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.DATA_RETRIEVAL,
        task_mode="execute",
        presentation="text",
        location_mode="none",
        capability_queries=["hospitals"],
    )

    outcome = await _loop(provider).run(
        AgentLoopRequest(
            provider="fake",
            model="fake-model",
            state=state,
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
            max_validation_corrections=2,
            max_same_failed_fingerprint=2,
        )
    )

    repeat = next(
        item
        for item in state.tool_results
        if item.error is not None and item.error.code == "repeated_failed_fingerprint"
    )
    assert repeat.data is not None
    feedback = repeat.data
    assert "'test_tool'" in repeat.summary and feedback["valid_tools"] == ["test_tool"]
    assert any(
        "finish with an answer" in action for action in feedback["allowed_next_actions"]
    )
    assert outcome.stopped_reason == "failed"
    assert outcome.failure_category == "model_capability"
    assert state.termination_reason == "model_incapable"
    assert "valid tools and arguments were available" in outcome.final_text


###############################################################################
def test_stop_text_carries_the_provider_reason_for_an_empty_result() -> None:
    state = _state()
    state.tool_results = [
        ToolResult(
            call_id="gibs",
            tool_name="execute_geospatial_capability",
            status="valid_empty",
            summary="No matching data.",
            metadata=ToolExecutionMetadata(
                duration_ms=0,
                warnings=[
                    "No imagery is published for 2026-11-03; the latest available date is 2026-11-02."
                ],
            ),
        )
    ]

    note = empty_result_note(state)

    assert "latest available date is 2026-11-02" in note
    assert empty_result_note(_state()) == ""


###############################################################################
def test_impossible_argument_value_ends_as_unsupported_request_with_the_valid_range() -> (
    None
):
    state = _state()
    state.validation_corrections = 3
    state.tool_results = [
        ToolResult(
            call_id="quake",
            tool_name="execute_geospatial_capability",
            status="failed",
            summary="Tool arguments failed semantic validation.",
            data={
                "issues": [
                    {
                        "path": "arguments.minmagnitude",
                        "code": "out_of_range",
                        "message": "arguments.minmagnitude: number 15 is outside the valid range (maximum 10).",
                    }
                ]
            },
            metadata=ToolExecutionMetadata(duration_ms=0),
        )
    ]
    stop = evaluate_stop(
        state,
        state.tool_results,
        max_consecutive_tool_failures=3,
        max_validation_corrections=2,
        max_discovery_attempts=2,
    )
    assert stop is not None and stop[0] == "unsupported_request"
    assert "maximum 10" in stop[1]

    outcome = _loop(FakeProvider([]))._outcome(  # pyright: ignore[reportPrivateUsage]
        state,
        stop[1],
        stop[0],
        AgentLoopRequest(
            provider="fake",
            model="fake-model",
            state=state,
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
        ),
    )
    assert outcome.stopped_reason == "insufficient_evidence"
    assert outcome.failure_category is None


###############################################################################
def _map_request_state() -> AgentRunState:
    state = _state()
    state.user_message = "Show wildfire hotspots in Portugal on the map"
    route = CapabilityRoute(
        primary_domain=CapabilityDomain.DATA_RETRIEVAL,
        task_mode="execute",
        presentation="map",
        location_mode="target",
        target_refs=["Portugal"],
        capability_queries=["wildfire hotspots"],
    )
    state.route = route
    state.location_refs = {
        "portugal": ResolvedLocation(label="Portugal", latitude=39.4, longitude=-8.2)
    }
    compile_native_goal(state, route)
    return state


###############################################################################
@pytest.mark.asyncio
async def test_answer_describing_a_map_whose_render_failed_is_replaced_and_the_gap_disclosed() -> (
    None
):
    provider = FakeProvider([])
    state = _map_request_state()
    state.render_observations = [
        RenderObservation(
            map_session_id="map-1",
            collection_revision=1,
            attempt=1,
            status="failed",
            failure_code="render_timeout",
            recovery="terminal",
        )
    ]
    request = AgentLoopRequest(
        provider="fake",
        model="fake-model",
        state=state,
        budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
    )
    loop = _loop(provider)

    checked = await loop._verified_answer_text(  # pyright: ignore[reportPrivateUsage]
        request,
        "What's on the map: a thermal-anomaly overlay for Portugal.",
        reason="test",
    )

    assert checked == ""
    assert "could not be confirmed" in with_disclosure(state, "Hotspots found.")


###############################################################################
def test_verified_empty_data_ends_the_run_with_the_unpresented_map_disclosed() -> None:
    state = _map_request_state()
    state.tool_results.append(
        ToolResult(
            call_id="usgs",
            tool_name="execute_geospatial_capability",
            status="valid_empty",
            summary="No events matched.",
            semantic_outcome="resolved",
            metadata=ToolExecutionMetadata(
                duration_ms=1,
                capability_id="usgs_earthquakes",
                result_type="features",
                coverage={"query_complete": True, "data_valid": True},
            ),
        )
    )

    assert data_verified_empty(state)
    answer = with_disclosure(state, "No matching events were found.")
    assert "Not delivered: the requested map" in answer


###############################################################################
# Trimmed from the recorded S12 conversation (conv_9bf5e08a, turns 2-4): a text
# follow-up on a basemap-only map, comparing the evidence of two earlier turns.
_S12_VIENNA = "evidence_76ca50d1c7af4156ac776555fe5d748f"
_S12_PRAGUE = "evidence_713f3125e3764d36a17578b319898f54"
_S12_UNITS = {
    "temperature_2m": "°C",
    "precipitation": "mm",
    "relative_humidity_2m": "%",
}
_S12_PARENTS: dict[str, tuple[dict[str, str], dict[str, Any]]] = {
    _S12_VIENNA: (
        {"location_ref": "vienna", "resolved_location": "Vienna, Austria"},
        {
            "category": "wind",
            "id": "openmeteo:wind:48.2084:16.3725",
            "latitude": 48.2083537,
            "longitude": 16.3725042,
            "name": "Open-Meteo wind forecast",
            "precipitation": 0.0,
            "precipitation_probability": 0,
            "relative_humidity_2m": 60,
            "source": "openmeteo",
            "metadata": {"humidity": 60, "pressure": 1002.5, "units": _S12_UNITS},
            "temperature_2m": 10.0,
            "weather_code": 1,
        },
    ),
    _S12_PRAGUE: (
        {"location_ref": "prague, czechia", "resolved_location": "Prague, Czechia"},
        {
            "category": "wind",
            "id": "openmeteo:wind:50.0875:14.4213",
            "latitude": 50.0874654,
            "longitude": 14.4212535,
            "name": "Open-Meteo wind forecast",
            "precipitation": 0.0,
            "precipitation_probability": 0,
            "relative_humidity_2m": 72,
            "source": "openmeteo",
            "metadata": {"humidity": 72, "pressure": 1002.9, "units": _S12_UNITS},
            "temperature_2m": 6.7,
            "weather_code": 0,
        },
    ),
}


###############################################################################
class _S12Evidence:
    """Evidence store holding the two recorded parents."""

    # -------------------------------------------------------------------------
    def __init__(self) -> None:
        self.records = {
            ref: (
                AgentEvidenceSummary(
                    evidence_id=ref,
                    kind="vector",
                    media_type="application/json",
                    status="available",
                    summary={
                        "capability_id": "get_weather_forecast",
                        "units": _S12_UNITS,
                        "query": query,
                        "coverage": {
                            "type": "point",
                            "spatial_scope_satisfied": True,
                            "temporal_scope_satisfied": True,
                        },
                        # The nested shape the model reads next to flat records.
                        "observations": {"temperature_2m": feature["temperature_2m"]},
                    },
                    provenance={
                        "capability_id": "get_weather_forecast",
                        "provider_id": "openmeteo",
                    },
                    byte_size=1,
                    map_eligibility="renderable",
                ),
                json.dumps({"features": [feature]}).encode(),
            )
            for ref, (query, feature) in _S12_PARENTS.items()
        }

    # -------------------------------------------------------------------------
    def create(self, **kwargs: Any) -> AgentEvidenceSummary:
        return AgentEvidenceSummary(
            evidence_id="evidence_e00afa0ff5074a97a35f438ce807085b",
            kind=kwargs["kind"],
            media_type=kwargs["media_type"],
            status=kwargs["status"],
            summary=kwargs["summary"],
            provenance=kwargs["provenance"],
            byte_size=1,
            map_eligibility="renderable",
        )

    # -------------------------------------------------------------------------
    def get_payload(
        self, ref: str, **kwargs: Any
    ) -> tuple[AgentEvidenceSummary, bytes] | None:
        return self.records.get(ref)


###############################################################################
async def _s12_turn_four() -> AgentLoopRequest:
    """State of the recorded turn after its failed and its successful transform."""

    question = "Which of the two is warmer, and by how many degrees?"
    analysis = AgentAnalysisIntent(
        kind="rank", metric="current temperature", order="descending", top_k=2
    )
    vienna = ResolvedLocation(
        label="Vienna, Austria", latitude=48.2083537, longitude=16.3725042
    )
    state = AgentRunState(
        request_id="run_89f61a56",
        conversation_id="conv_9bf5e08a",
        phase=AgentPhase.EVALUATE_STOP,
        user_message=question,
        route=CapabilityRoute(
            primary_domain=CapabilityDomain.DATA_RETRIEVAL,
            task_mode="execute",
            presentation="text",
            location_mode="none",
            analysis=analysis,
            operation="inspect",
        ),
        goal=AgentGoal(
            goal=question,
            task_mode="execute",
            presentation="text",
            operation="inspect",
            location_mode="none",
            analysis=analysis,
            obligations=[
                RequestObligation(id="data", kind="data"),
                RequestObligation(
                    id="analysis:rank", kind="analysis", variable="current temperature"
                ),
            ],
        ),
        completion_contract=CompletionContract(
            operation="inspect",
            data_requirement="provider_data",
            requirements=["result_locations_derived", "required_data_retrieved"],
        ),
        evidence_refs=[_S12_VIENNA, _S12_PRAGUE],
        location_refs={
            "vienna": vienna,
            "prague, czechia": ResolvedLocation(
                label="Prague, Czechia", latitude=50.0874654, longitude=14.4212535
            ),
        },
        active_map_session=MapSession(
            session_id="candidate-373f8682",
            resolved_location=vienna,
            basemap_id="osm_default",
            viewport=ViewportPolicy(
                center_latitude=48.2083537, center_longitude=16.3725042
            ),
            basemap={"id": "osm_default", "label": "OpenStreetMap"},
            overlay_collection=OverlayCollectionState(),
        ),
    )
    handler = EvidenceToolHandler(repository=_S12Evidence())  # type: ignore[arg-type]
    for field in ("observations.temperature_2m", "temperature_2m"):
        state.tool_results.append(
            await handler.transform(
                TransformEvidenceInput.model_validate(
                    {
                        "evidence_refs": [_S12_VIENNA, _S12_PRAGUE],
                        "operations": [
                            {"op": "sort", "field": field, "descending": True},
                            {"op": "limit", "value": 2},
                        ],
                    }
                ),
                state,
            )
        )
    return AgentLoopRequest(
        provider="fake",
        model="fake-model",
        state=state,
        budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
    )


###############################################################################
@pytest.mark.asyncio
async def test_s12_comparison_answer_survives_and_grounds_on_each_places_figure() -> (
    None
):
    # The recorded run lost its answer to "claims 'one point per city' but only 0 verified".
    draft = "Of the two cities, Vienna is warmer by 3.3 °C (10.0 °C vs 6.7 °C), from one point per city."
    provider = FakeProvider([LLMResult(content=draft)])
    request = await _s12_turn_four()

    answer = await _loop(provider)._finalize_completed_request(request, provider, [])  # pyright: ignore[reportPrivateUsage]

    assert answer == draft
    analysis = next(
        item
        for item in completion_summary(request.state).obligations
        if item.kind == "analysis"
    )
    assert analysis.status == "met"
    assert analysis.cite_groups == [[10.0], [6.7]]


###############################################################################
@pytest.mark.asyncio
async def test_s12_irrelevant_answer_is_replaced_by_the_compared_figures() -> None:
    irrelevant = "Top results:\n- Open-Meteo wind forecast: precipitation 0, precipitation probability 0"
    provider = FakeProvider([LLMResult(content=irrelevant)])
    request = await _s12_turn_four()

    answer = await _loop(provider)._finalize_completed_request(request, provider, [])  # pyright: ignore[reportPrivateUsage]

    assert "precipitation" not in answer and "Top results" not in answer
    assert "Vienna, Austria: temperature 2m 10 °C" in answer
    assert "Prague, Czechia: temperature 2m 6.7 °C" in answer
    assert "difference 3.3 °C" in answer


###############################################################################
@pytest.mark.asyncio
async def test_s12_the_nested_path_a_summary_shows_addresses_the_flat_records() -> None:
    request = await _s12_turn_four()
    shown_path, _ = request.state.tool_results
    assert shown_path.status == "success"
    assert [record["temperature_2m"] for record in shown_path.data["preview"]] == [
        10.0,
        6.7,
    ]


###############################################################################
def _place_route(**changes: Any) -> CapabilityRoute:
    return CapabilityRoute(
        **{
            "primary_domain": CapabilityDomain.MAP_RENDERING,
            "task_mode": "execute",
            "presentation": "map",
            "location_mode": "target",
            "target_refs": ["San Mauro Torinese", "Lyon"],
            **changes,
        }
    )


###############################################################################
def test_route_places_are_looked_up_when_every_type_is_stated() -> None:
    tools = ["resolve_geospatial_location"]
    state = _state()
    state.route = _place_route(
        target_types={"san mauro torinese": "municipality", "Lyon": "city"}
    )

    calls = route_target_calls(state, tools)
    assert [call.arguments for call in calls] == [
        {"query": "San Mauro Torinese", "expected_location_type": "municipality"},
        {"query": "Lyon", "expected_location_type": "city"},
    ]
    assert len({call.id for call in calls}) == 2
    assert route_target_calls(state, []) == []

    # A coordinate pair is exact without a type.
    state.route = _place_route(target_refs=["45.76, 4.83"])
    assert [call.arguments for call in route_target_calls(state, tools)] == [
        {"query": "45.76, 4.83"}
    ]


###############################################################################
def test_a_place_without_a_type_leaves_the_lookup_to_the_model() -> None:
    tools = ["resolve_geospatial_location"]
    state = _state()
    # An unknown type is dropped instead of rejecting the route.
    state.route = _place_route(
        target_types={"San Mauro Torinese": "township", "Lyon": "city"}
    )
    assert state.route.target_types == {"Lyon": "city"}
    assert route_target_calls(state, tools) == []

    # After a correction the model answered with text instead, so the server
    # looks the places up rather than spending another step.
    state.no_progress_corrections = 1
    assert [
        call.arguments.get("query") for call in route_target_calls(state, tools)
    ] == [
        "San Mauro Torinese",
        "Lyon",
    ]


###############################################################################
def test_ranked_earthquake_findings_include_utc_event_time() -> None:
    state = _state()
    state.tool_results.append(
        ToolResult(
            call_id="rank",
            tool_name="transform_evidence",
            status="success",
            summary="Strongest earthquake",
            data={
                "preview": [
                    {
                        "category": "earthquake",
                        "magnitude": 5.9,
                        "time": "2026-12-09T14:49:05Z",
                    }
                ]
            },
            metadata=ToolExecutionMetadata(duration_ms=1),
        )
    )
    findings = evidence_findings(state)
    assert "magnitude 5.9" in findings
    assert "2026-12-09 14:49:05 UTC" in findings


###############################################################################
def test_an_inspected_listing_answers_with_its_total() -> None:
    result = ToolResult(
        call_id="list",
        tool_name="inspect_evidence",
        status="success",
        summary="Read stored records.",
        data={
            "result": {
                "records": [{"name": "Farmacia Uno"}],
                "pagination": {"offset": 0, "returned": 1, "total": 8},
            }
        },
        metadata=ToolExecutionMetadata(duration_ms=1),
    )
    assert 8.0 in _value_numbers(result, None)


###############################################################################
def test_a_join_answers_with_the_number_of_records_it_matched() -> None:
    result = ToolResult(
        call_id="near",
        tool_name="transform_evidence",
        status="success",
        summary="Created derived evidence with 61 records, 23 of them matched.",
        data={
            "record_count": 61,
            "joined_record_count": 23,
            "preview": [
                {"name": "Farmacia Uno", "joined_count": 1},
                {"name": "Farmacia Due", "joined_count": 0},
            ],
        },
        metadata=ToolExecutionMetadata(duration_ms=1),
    )
    assert 23.0 in _value_numbers(result, None)

    state = _state()
    state.tool_results.append(result)
    findings = evidence_findings(state)
    assert "23 of 61 records matched" in findings
    assert "Farmacia Uno" in findings and "Farmacia Due" not in findings


###############################################################################
def test_run_deadline_keeps_findings_already_retrieved() -> None:
    provider = FakeProvider([])
    request = _exhausted_weather_request(provider)

    outcome = _loop(provider)._deadline_outcome(  # pyright: ignore[reportPrivateUsage]
        request.state, request, ""
    )

    assert outcome.stopped_reason == "run_deadline_exhausted"
    assert "27.3 °C" in outcome.final_text
    assert "run time limit was reached" in outcome.final_text
    assert request.state.termination_reason == "run_deadline_exhausted"


###############################################################################
def test_model_failure_message_keeps_findings_already_retrieved() -> None:
    provider = FakeProvider([])
    request = _exhausted_weather_request(provider)
    loop = _loop(provider)

    text = with_findings(
        request.state,
        loop.capability_router.capability_registry,
        "The selected model could not complete this request.",
    )

    assert "27.3 °C" in text
    assert text.endswith("The selected model could not complete this request.")


###############################################################################
def test_iteration_limit_stop_records_its_termination_reason() -> None:
    provider = FakeProvider([])
    request = _exhausted_weather_request(provider)

    _loop(provider)._outcome(  # pyright: ignore[reportPrivateUsage]
        request.state, "partial", "iteration_budget_exhausted", request
    )

    assert request.state.termination_reason == "iteration_budget_exhausted"


###############################################################################
@pytest.mark.asyncio
async def test_terminal_synthesis_sends_its_summary_when_context_is_hydrated() -> None:
    provider = FakeProvider([LLMResult(content="Rome is 27.3 °C right now.")])
    request = _exhausted_weather_request(provider)

    answer = await _loop(provider)._terminal_synthesis(  # pyright: ignore[reportPrivateUsage]
        request, provider, [], reason="iteration_exhaustion"
    )

    sent = provider.requests[0]["request"].messages
    assert answer == "Rome is 27.3 °C right now."
    assert '"observation_type":"completion_summary"' in sent[-1]["content"]


###############################################################################
@pytest.mark.asyncio
async def test_answer_cut_off_at_the_output_limit_is_rewritten_not_accepted() -> None:
    provider = FakeProvider(
        [
            _text_route_call(),
            LLMResult(
                content="Hospitals found: first, second, thi", finish_reason="length"
            ),
            LLMResult(content="Hospitals found: three in total."),
        ]
    )
    outcome = await _loop(provider).run(
        AgentLoopRequest(
            provider="fake",
            model="fake-model",
            state=_state(),
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
        )
    )

    assert outcome.final_text == "Hospitals found: three in total."
    assert provider.requests[-1]["kwargs"]["tool_choice"] == "none"


###############################################################################
@pytest.mark.asyncio
async def test_answer_cut_off_twice_is_kept_with_a_disclosure() -> None:
    provider = FakeProvider(
        [
            _text_route_call(),
            LLMResult(content="Hospitals found: first, sec", finish_reason="length"),
            LLMResult(content="Hospitals found: fir", finish_reason="length"),
        ]
    )
    outcome = await _loop(provider).run(
        AgentLoopRequest(
            provider="fake",
            model="fake-model",
            state=_state(),
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
        )
    )

    assert outcome.final_text.startswith("Hospitals found: fir")
    assert "output-token limit" in outcome.final_text


###############################################################################
def test_limitation_disclosure_replaces_the_models_own_note(monkeypatch) -> None:
    monkeypatch.setattr(
        "server.services.agent.answer_text.pending_native_requirements",
        lambda _state: ["required_data_retrieved"],
    )
    text = (
        "Lugano is resolved, but the hospital retrieval failed again.\n\n"
        "Not completed: required data not retrieved, no map prepared."
    )

    disclosed = limitation_disclosure(_state(), text)

    assert disclosed.count("Not completed:") == 1
    assert disclosed.startswith("Lugano is resolved")
    assert "required data not retrieved, no map prepared" not in disclosed


###############################################################################
def test_provider_failure_sentence_names_the_source_without_diagnostics() -> None:
    metadata = ToolExecutionMetadata(
        duration_ms=0,
        provider_id="overpass",
        capability_label="Overpass POI Amenities",
    )
    message = (
        "The provider is temporarily unavailable. "
        "(failure class: transient; 3 attempt(s))"
    )

    sentence = (
        f"{provider_failure_subject(metadata)} {provider_failure_clause(message)}"
    )

    assert sentence == (
        "The Overpass POI Amenities source is temporarily unavailable after 3 attempts"
    )


###############################################################################
@pytest.mark.asyncio
async def test_a_closing_call_that_asks_for_a_tool_reopens_the_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "server.services.agent.agent_loop.data_verified_empty", lambda state: True
    )
    wanted = LLMResult(
        content='<|DSML| calls>\n<|DSML| invoke name="inspect_evidence">'
    )

    def call(call_id: str) -> LLMResult:
        return LLMResult(
            content="",
            tool_calls=[LLMToolCall(id=call_id, name="test_tool", arguments={})],
        )

    provider = FakeProvider(
        [
            _text_route_call(),
            call("fetch"),
            wanted,
            wanted,
            call("read"),
            LLMResult(content="Two floods and one earthquake."),
        ]
    )
    outcome = await _loop(provider).run(
        AgentLoopRequest(
            provider="fake",
            model="fake-model",
            state=_state(),
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
        )
    )

    assert outcome.stopped_reason == "goal_satisfied"
    assert outcome.final_text == "Two floods and one earthquake."
    assert len(provider.requests) == 6

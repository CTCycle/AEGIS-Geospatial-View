from __future__ import annotations
import asyncio
from collections import deque
from types import SimpleNamespace
from typing import Any, cast
import pytest
from pydantic import BaseModel
from server.domain.agent.capability_domains import CapabilityDomain
from server.domain.agent.capability_route import (
    AgentPhase,
    AgentRunState,
    CapabilityRoute,
)
from server.domain.agent.decision import ResolvedLocation
from server.domain.agent.reliability import AgentExecutionBudget
from server.domain.agent.tool_result import ToolExecutionMetadata, ToolResult
from server.domain.agent.tools import RegisteredTool
from server.domain.llm.types import LLMResult, LLMToolCall, LLMToolDefinition
from server.services.agent.agent_loop import AgentLoop
from server.services.agent.run_context import AgentLoopOutcome
from server.services.agent.capability_router import CapabilityRouter
from server.services.agent.native_orchestrator import NativeAgentOrchestrator
from server.services.agent.turn_runner import (
    AgentTurnRequest,
    AgentTurnRunner,
    _operation,
)
from server.services.agent.tool_definitions import RouteRequestInput
from server.services.agent.tool_executor import ToolExecutor
from server.services.agent.tool_registry import ToolRegistry
from server.domain.agent.context import AgentContextPackage, ConversationDirective
from server.services.agent.agent_state_factory import AgentStateFactory

# --- test_turn.py ---


###############################################################################
class _Provider:
    # -------------------------------------------------------------------------
    def __init__(self, results: list[LLMResult]) -> None:
        self.results = deque(results)
        self.calls = 0

    # -------------------------------------------------------------------------
    async def achat(self, _request: Any, **_kwargs: Any) -> LLMResult:
        self.calls += 1
        return self.results.popleft()


###############################################################################
class _Factory:
    # -------------------------------------------------------------------------
    def __init__(self, provider: _Provider) -> None:
        self.provider = provider

    # -------------------------------------------------------------------------
    def get_provider(self, _provider: str) -> _Provider:
        return self.provider


###############################################################################
class _CapabilityRegistry:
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
    def get_capability(self, capability_id: str) -> dict[str, Any] | None:
        return {"id": capability_id} if capability_id == "places:hospitals" else None

    # -------------------------------------------------------------------------
    def shortlist(self, **_kwargs: Any) -> list[dict[str, Any]]:
        return [{"id": "places:hospitals"}]


###############################################################################
class _RuntimeRegistry:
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
class _Input(BaseModel):
    pass


###############################################################################
async def _handler(_arguments: BaseModel, _state: Any) -> ToolResult:
    return ToolResult(
        call_id="handler",
        tool_name="test_tool",
        status="success",
        summary="ok",
        metadata=ToolExecutionMetadata(duration_ms=0),
    )


###############################################################################
def _runner(provider: _Provider) -> AgentTurnRunner:
    runtime = _RuntimeRegistry()
    registry = ToolRegistry(runtime_registry=runtime)  # type: ignore[arg-type]
    registry.register(
        RegisteredTool(
            definition=LLMToolDefinition(
                name="route_request",
                description="Test route",
                parameters_json_schema=RouteRequestInput.model_json_schema(),
            ),
            input_model=RouteRequestInput,
            handler=_handler,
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
                description="Test tool",
                parameters_json_schema={"type": "object"},
            ),
            input_model=_Input,
            handler=_handler,
            domains=frozenset({CapabilityDomain.DATA_RETRIEVAL}),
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
    loop = AgentLoop(
        provider_factory=_Factory(provider),  # type: ignore[arg-type]
        capability_router=CapabilityRouter(
            capability_registry=_CapabilityRegistry(),  # type: ignore[arg-type]
            runtime_registry=runtime,  # type: ignore[arg-type]
        ),
        tool_registry=registry,
        tool_executor=ToolExecutor(tool_registry=registry),
    )
    return AgentTurnRunner(agent_loop=loop)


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
def _text_route_call() -> LLMResult:
    """A route whose answer needs no retrieved data."""

    route = _route_call()
    route.tool_calls[0].arguments.update(
        primary_domain="conversation", task_mode="answer", capability_queries=[]
    )
    return route


###############################################################################
async def _run(provider: _Provider):
    return await _runner(provider).run(
        AgentTurnRequest(
            request_id="request-1",
            conversation_id="conversation-1",
            user_message="find hospitals",
            provider="fake",
            model="fake-model",
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
        )
    )


###############################################################################
@pytest.mark.asyncio
async def test_native_runner_returns_bounded_response_contract() -> None:
    response = await _run(
        _Provider([_text_route_call(), LLMResult(content="Found them.")])
    )

    assert response.assistant_message == "Found them."
    assert response.route is not None
    assert response.operation.kind == "direct_answer"
    assert response.presentation_status == "not_requested"
    assert response.execution_trace is not None
    assert response.execution_trace["transition_trace"]


###############################################################################
@pytest.mark.asyncio
async def test_native_runner_marks_map_text_without_candidate_failed() -> None:
    route = _route_call()
    route.tool_calls[0] = LLMToolCall(
        id="route-map",
        name="route_request",
        arguments={
            "primary_domain": "map_rendering",
            "task_mode": "execute",
            "presentation": "map",
            "location_mode": "none",
        },
    )
    response = await _run(_Provider([route, LLMResult(content="Map ready.")]))

    assert response.operation.status == "failed"
    assert response.presentation_status == "failed"


###############################################################################
@pytest.mark.asyncio
async def test_native_runner_preserves_location_refs_in_response() -> None:
    location = ResolvedLocation(
        label="Rome",
        latitude=41.9028,
        longitude=12.4964,
        country="Italy",
        city="Rome",
        location_type="city",
        source="test",
        confidence=1.0,
    )
    response = await _runner(
        _Provider([_route_call(), LLMResult(content="Found Rome.")])
    ).run(
        AgentTurnRequest(
            request_id="request-location",
            conversation_id="conversation-location",
            user_message="find hospitals in Rome",
            provider="fake",
            model="fake-model",
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
            location_refs={"rome": location},
        )
    )

    assert response.location_refs["rome"] == location


###############################################################################
@pytest.mark.asyncio
async def test_native_runner_exposes_control_stops_as_failed_operations() -> None:
    response = await _runner(_Provider([])).run(
        AgentTurnRequest(
            request_id="request-cancelled",
            conversation_id="conversation-cancelled",
            user_message="find hospitals",
            provider="fake",
            model="fake-model",
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
            run_state_check=lambda: "cancelled",
        )
    )

    assert response.operation.kind == "error"
    assert response.operation.status == "failed"
    assert response.operation.failure_category == "cancelled"


###############################################################################
@pytest.mark.parametrize(
    ("message", "kind", "status"),
    [
        ("No source provides this; here is what is known.", "direct_answer", "partial"),
        ("", "error", "failed"),
    ],
)
def test_disclosed_evidence_gap_is_a_partial_answer_not_a_failure(
    message: str, kind: str, status: str
) -> None:
    outcome = AgentLoopOutcome(
        final_text=message,
        state=AgentRunState(
            request_id="request-gap",
            conversation_id="conversation-gap",
            phase=AgentPhase.ROUTE_REQUEST,
            user_message="find it",
        ),
        stopped_reason="insufficient_evidence",
        model_calls=1,
    )

    operation = _operation(outcome, None, message)

    assert (operation.kind, operation.status) == (kind, status)


###############################################################################
def test_a_run_whose_map_never_rendered_is_reported_as_failed() -> None:
    message = "The map could not be shown."
    outcome = AgentLoopOutcome(
        final_text=message,
        state=AgentRunState(
            request_id="request-render",
            conversation_id="conversation-render",
            phase=AgentPhase.ROUTE_REQUEST,
            user_message="show it",
        ),
        stopped_reason="render_recovery_exhausted",
        model_calls=1,
    )

    operation = _operation(outcome, None, message)

    assert (operation.kind, operation.status) == ("error", "failed")
    assert operation.failure_category == "render_recovery_exhausted"


###############################################################################
@pytest.mark.asyncio
async def test_native_runner_resumes_a_valid_checkpoint_without_rerouting() -> None:
    state = AgentRunState(
        request_id="request-resume",
        conversation_id="conversation-resume",
        phase=AgentPhase.MODEL_STEP,
        user_message="find hospitals",
        route=CapabilityRoute(
            primary_domain=CapabilityDomain.CONVERSATION,
            task_mode="answer",
            presentation="text",
            location_mode="none",
        ),
        capability_ids=["places:hospitals"],
    )
    provider = _Provider([LLMResult(content="The resumed run completed.")])

    response = await _runner(provider).run(
        AgentTurnRequest(
            request_id="request-resume",
            conversation_id="conversation-resume",
            user_message="find hospitals",
            provider="fake",
            model="fake-model",
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
            run_id="run-resume",
            run_version=2,
            conversation_revision=4,
            checkpoint=state.checkpoint(),
        )
    )

    assert response.assistant_message == "The resumed run completed."
    assert response.operation.kind == "direct_answer"
    assert response.execution_trace["checkpoint"]["request_id"] == "request-resume"
    assert provider.calls == 1


###############################################################################
@pytest.mark.asyncio
async def test_native_runner_persists_safe_checkpoint_boundaries() -> None:
    checkpoints: list[AgentRunState] = []

    async def record_checkpoint(state: AgentRunState) -> None:
        checkpoints.append(AgentRunState.from_checkpoint(state.checkpoint()))

    provider = _Provider([_text_route_call(), LLMResult(content="Completed safely.")])
    response = await _runner(provider).run(
        AgentTurnRequest(
            request_id="request-checkpoint",
            conversation_id="conversation-checkpoint",
            user_message="find hospitals",
            provider="fake",
            model="fake-model",
            budget=AgentExecutionBudget(total_seconds=10, hard_max_seconds=10),
            checkpoint_callback=record_checkpoint,
        )
    )

    assert response.assistant_message == "Completed safely."
    assert len(checkpoints) >= 2
    assert checkpoints[0].route is not None
    assert checkpoints[-1].budget_snapshot["model_calls"] == 2


###############################################################################
@pytest.mark.asyncio
async def test_run_policy_snapshot_survives_settings_change_and_checkpoint(
    monkeypatch,
) -> None:
    from server.configurations.settings import AgentExecutionSettings
    from server.domain.geospatial.providers import (
        current_provider_policy,
        ProviderExecutionPolicy,
    )
    from server.services.agent.run_context import AgentLoopOutcome

    captured = []

    async def capture(loop, request):
        captured.append(
            (
                request,
                loop.tool_executor.timeout_seconds,
                current_provider_policy(ProviderExecutionPolicy()).timeout_seconds,
            )
        )
        return AgentLoopOutcome(
            state=request.state,
            final_text="Done",
            stopped_reason="goal_satisfied",
            model_calls=0,
        )

    monkeypatch.setattr(AgentLoop, "run", capture)
    runner = _runner(_Provider([]))
    original_timeout = runner.agent_loop.tool_executor.timeout_seconds
    old = AgentExecutionSettings(
        max_iterations=4, tool_execution_seconds=8, provider_request_seconds=3
    )
    new = AgentExecutionSettings(
        max_iterations=9, tool_execution_seconds=18, provider_request_seconds=6
    )

    def request(policy, checkpoint=None):
        return AgentTurnRequest(
            request_id="r",
            conversation_id="c",
            user_message="test",
            provider="fake",
            model="fake-model",
            budget=AgentExecutionBudget(),
            execution_settings=policy,
            checkpoint=checkpoint,
        )

    await runner.run(request(old))
    checkpoint = captured[0][0].state.checkpoint()
    await runner.run(request(new))
    await runner.run(request(new, checkpoint))
    assert [item[0].max_iterations for item in captured] == [4, 9, 4]
    assert [item[1:] for item in captured] == [(8, 3), (18, 6), (8, 3)]
    assert captured[-1][0].state.execution_policy == old.model_dump()
    assert runner.agent_loop.tool_executor.timeout_seconds == original_timeout
    assert current_provider_policy(ProviderExecutionPolicy()).timeout_seconds == 10


###############################################################################
@pytest.mark.asyncio
async def test_each_run_calls_the_model_under_its_own_transport_policy() -> None:
    from server.configurations.settings import AgentExecutionSettings
    from server.services.llm.factory import LLMFactory

    attempts_allowed: list[int] = []

    class _ScopedFactory(LLMFactory):
        def get_provider(self, _provider: str) -> Any:
            factory = self

            class _Unavailable:
                async def achat(self, _request: Any, **_kwargs: Any) -> LLMResult:
                    attempts_allowed.append(factory.transport_policy.max_attempts)
                    raise ConnectionError("connection refused")

            return _Unavailable()

    runner = _runner(_Provider([]))
    runner.agent_loop.provider_factory = _ScopedFactory(
        settings_repo=cast(Any, None),
        credentials_repo=cast(Any, None),
        crypto_service=cast(Any, None),
    )
    for attempts in (1, 3):
        attempts_allowed.clear()
        await runner.run(
            AgentTurnRequest(
                request_id="r",
                conversation_id="c",
                user_message="find hospitals",
                provider="fake",
                model="fake-model",
                budget=AgentExecutionBudget(),
                execution_settings=AgentExecutionSettings(
                    model_max_attempts=attempts,
                    retry_backoff_base_seconds=0.001,
                    retry_backoff_max_seconds=0.001,
                ),
            )
        )
        # The provider and the loop's own retry limit both follow the request.
        assert attempts_allowed == [attempts] * attempts


# --- test_agent_state_factory.py ---


###############################################################################
def test_factory_creates_bounded_receive_state() -> None:
    state = AgentStateFactory.create(
        request_id="request-1",
        conversation_id="conversation-1",
        user_message="  show traffic  ",
        evidence_refs=["evidence:1", "evidence:1"],
    )

    assert state.user_message == "show traffic"
    assert state.phase.value == "receive_request"
    assert state.evidence_refs == ["evidence:1"]


###############################################################################
def test_factory_hydrates_the_complete_native_context_package() -> None:
    package = AgentContextPackage(
        current_user_message="show traffic",
        active_directives=[
            ConversationDirective(
                directive_id="directive-1",
                normalized_text="exclude motorways",
                original_user_text="exclude motorways",
                source_turn_index=1,
            )
        ],
        task_state={"active_task_id": "task-1"},
        map_memory={"revision": 4},
        summary={"through_turn_index": 2},
        recent_messages=[{"role": "assistant", "content": "Previous result."}],
        relevant_tool_outcomes=[{"evidence_id": "evidence:1"}],
        policy_constraints={"allowed_tool_names": ["discover"]},
        included_message_ids=[1, 3],
        omitted_message_ids=[2],
        summarized_through_turn_index=2,
        context_allocation={"usable_input_tokens": 1000},
    )

    state = AgentStateFactory.create(
        request_id="request-1",
        conversation_id="conversation-1",
        user_message="show traffic",
        context_package=package,
    )

    assert state.active_directives[0]["normalized_text"] == "exclude motorways"
    assert state.task_state == {"active_task_id": "task-1"}
    assert state.map_memory == {"revision": 4}
    assert state.recent_messages[0]["role"] == "assistant"
    assert state.relevant_tool_outcomes[0]["evidence_id"] == "evidence:1"
    assert state.policy_constraints == {"allowed_tool_names": ["discover"]}
    assert state.included_message_ids == [1, 3]
    assert state.omitted_message_ids == [2]
    assert state.summarized_through_turn_index == 2


###############################################################################
@pytest.mark.parametrize(
    "kwargs",
    [
        {"request_id": "r", "conversation_id": "c", "user_message": ""},
        {"request_id": "", "conversation_id": "c", "user_message": "hello"},
    ],
)
def test_factory_rejects_invalid_lifecycle_inputs(kwargs: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        AgentStateFactory.create(**kwargs)


###############################################################################
@pytest.mark.asyncio
async def test_orchestrator_serializes_turns_and_drops_idle_conversation_locks() -> (
    None
):
    orchestrator = NativeAgentOrchestrator(
        agent_turn_runner=cast(Any, None),
        settings_repo=cast(Any, None),
        history_service=cast(Any, None),
        conversation_repository=cast(Any, None),
    )
    active = max_active = 0

    async def run_serialized(payload: Any, *_args: Any, **_kwargs: Any) -> Any:
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.01)
        active -= 1
        return payload.conversation_id

    orchestrator._run_serialized = run_serialized  # type: ignore[method-assign]
    payload = cast(Any, SimpleNamespace(conversation_id="conv-1"))

    results = await asyncio.gather(
        orchestrator.run_turn(payload), orchestrator.run_turn(payload)
    )

    assert results == ["conv-1", "conv-1"]
    assert max_active == 1
    assert orchestrator._conversation_locks == {}

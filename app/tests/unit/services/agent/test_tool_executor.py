from __future__ import annotations

import asyncio
from typing import Any, cast

import pytest
from pydantic import BaseModel, ConfigDict

from server.domain.agent.capability_domains import CapabilityDomain
from server.domain.agent.capability_route import (
    AgentPhase,
    AgentRunState,
    CapabilityRoute,
)
from server.domain.agent.reliability import (
    AgentExecutionBudget,
    ExecutionBudgetExceeded,
)
from server.domain.agent.tool_result import (
    ToolExecutionError,
    ToolExecutionMetadata,
    ToolResult,
)
from server.domain.agent.tools import RegisteredTool
from server.domain.llm.types import LLMToolCall, LLMToolDefinition
from server.services.agent.native_tools import (  # pyright: ignore[reportPrivateUsage]
    _capability_semantic_validator,
)
from server.services.agent.tool_definitions import ExecuteCapabilityInput
from server.services.agent.tool_executor import ToolExecutor
from server.services.agent.tool_registry import ToolRegistry


###############################################################################
class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: int


###############################################################################
class _ManifestInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    value: int
    arguments: dict[str, Any] = {}


###############################################################################
class _Policy:
    # -------------------------------------------------------------------------
    def __init__(
        self,
        allowed: bool = True,
        reason: str = "blocked",
        code: str = "policy_rejection",
        alternative_id: str = "",
    ) -> None:
        self.allowed = allowed
        self.reason = reason
        self.code = code
        self.alternative_id = alternative_id

    # -------------------------------------------------------------------------
    def authorize(
        self, _tool: RegisteredTool, _arguments: BaseModel, _state: AgentRunState
    ):
        return cast(
            Any,
            type(
                "Authorization",
                (),
                {
                    "allowed": self.allowed,
                    "reason": self.reason,
                    "metadata": {
                        "code": self.code,
                        "alternative_id": self.alternative_id,
                    },
                },
            )(),
        )


###############################################################################
def _state() -> AgentRunState:
    return AgentRunState(
        request_id="request-1",
        conversation_id="conversation-1",
        phase=AgentPhase.MODEL_STEP,
        user_message="Use the tool.",
    )


###############################################################################
def _budget() -> AgentExecutionBudget:
    return AgentExecutionBudget(total_seconds=5.0)


###############################################################################
def _tool(
    handler: Any,
    *,
    name: str = "test_tool",
    domains: frozenset[CapabilityDomain] | None = None,
    semantic_validator: Any | None = None,
    argument_schema_provider: Any | None = None,
    input_model: type[BaseModel] = _Input,
) -> RegisteredTool:
    def normalize(value: Any, call_id: str) -> ToolResult:
        return ToolResult(
            call_id=call_id,
            tool_name=name,
            status="success",
            summary=str(value),
            metadata=ToolExecutionMetadata(duration_ms=0),
        )

    return RegisteredTool(
        definition=LLMToolDefinition(
            name=name,
            description="Test tool",
            parameters_json_schema=input_model.model_json_schema(),
        ),
        input_model=input_model,
        handler=handler,
        domains=domains or frozenset({CapabilityDomain.DATA_RETRIEVAL}),
        phases=frozenset({AgentPhase.MODEL_STEP}),
        visibility="model",
        prerequisites=frozenset(),
        timeout_key="tool_execution_seconds",
        idempotent=True,
        result_normalizer=normalize,
        semantic_validator=semantic_validator,
        argument_schema_provider=argument_schema_provider,
    )


###############################################################################
def test_executor_validates_once_and_normalizes_success() -> None:
    calls: list[int] = []

    async def handler(arguments: _Input, _state: AgentRunState) -> dict[str, Any]:
        calls.append(arguments.value)
        return {"value": arguments.value}

    registry = ToolRegistry(runtime_registry=cast(Any, None))
    registry.register(_tool(handler))
    state = _state()
    result = asyncio.run(
        ToolExecutor(tool_registry=registry).execute_tool(
            LLMToolCall(id="call-1", name="test_tool", arguments={"value": 3}),
            state,
            _budget(),
        )
    )

    assert result.status == "success"
    assert calls == [3]
    assert state.tool_results == [result]
    assert state.tool_trace[0]["boundary"] == "tool_executor"


###############################################################################
def test_tool_executor_normalizes_observed_discovery_alias() -> None:
    calls: list[int] = []

    async def handler(arguments: _Input, _state: AgentRunState) -> dict[str, Any]:
        calls.append(arguments.value)
        return {"value": arguments.value}

    registry = ToolRegistry(runtime_registry=cast(Any, None))
    registry.register(
        _tool(
            handler,
            name="discover_geospatial_capabilities",
        )
    )

    result = asyncio.run(
        ToolExecutor(tool_registry=registry).execute_tool(
            LLMToolCall(
                id="alias",
                name="discover_capabilities",
                arguments={"value": 7},
            ),
            _state(),
            _budget(),
            exposed_tool_names={"discover_geospatial_capabilities"},
        )
    )

    assert result.status == "success"
    assert result.tool_name == "discover_geospatial_capabilities"
    assert calls == [7]


###############################################################################
def test_tool_without_domains_is_authorized_for_a_map_data_route() -> None:
    async def handler(arguments: _Input, _state: AgentRunState) -> dict[str, Any]:
        return {"value": arguments.value}

    registry = ToolRegistry(runtime_registry=cast(Any, None))
    registry.register(
        _tool(
            handler,
            domains=frozenset(),
        )
    )
    state = _state()
    state.route = CapabilityRoute(
        primary_domain=CapabilityDomain.MAP_RENDERING,
        secondary_domains=[CapabilityDomain.DATA_RETRIEVAL],
        task_mode="execute",
        presentation="map",
        location_mode="target",
    )

    result = asyncio.run(
        ToolExecutor(tool_registry=registry).execute_tool(
            LLMToolCall(id="any-domain", name="test_tool", arguments={"value": 3}),
            state,
            _budget(),
        )
    )

    assert result.status == "success"


###############################################################################
def test_malformed_call_never_reaches_the_handler() -> None:
    calls: list[int] = []

    async def handler(_arguments: _Input, _state: AgentRunState) -> dict[str, Any]:
        calls.append(1)
        return {}

    registry = ToolRegistry(runtime_registry=cast(Any, None))
    registry.register(_tool(handler))
    result = asyncio.run(
        ToolExecutor(tool_registry=registry).execute_tool(
            LLMToolCall(
                id="call-1",
                name="test_tool",
                arguments=None,
                parse_error="invalid_json",
            ),
            _state(),
            _budget(),
        )
    )

    assert result.error is not None
    assert result.error.error_type == "malformed_call"
    assert calls == []


###############################################################################
def test_registered_tool_call_outside_exact_exposure_set_is_rejected() -> None:
    calls: list[int] = []

    async def handler(arguments: _Input, _state: AgentRunState) -> dict[str, Any]:
        calls.append(arguments.value)
        return {"value": arguments.value}

    registry = ToolRegistry(runtime_registry=cast(Any, None))
    registry.register(_tool(handler))
    result = asyncio.run(
        ToolExecutor(tool_registry=registry).execute_tool(
            LLMToolCall(id="hidden", name="test_tool", arguments={"value": 1}),
            _state(),
            _budget(),
            exposed_tool_names={"another_tool"},
        )
    )

    assert result.error is not None
    assert result.error.error_type == "tool_not_exposed"
    assert result.error.code == "tool_not_exposed"
    # The model is told what it can call instead.
    assert result.data is not None
    assert result.data["valid_tools"] == ["another_tool"]
    assert "already succeeded" not in result.error.message
    assert calls == []

    state = _state()
    state.tool_results.append(
        ToolResult(
            call_id="earlier",
            tool_name="test_tool",
            status="success",
            summary="ok",
            metadata=ToolExecutionMetadata(duration_ms=0),
        )
    )
    repeated = asyncio.run(
        ToolExecutor(tool_registry=registry).execute_tool(
            LLMToolCall(id="again", name="test_tool", arguments={"value": 1}),
            state,
            _budget(),
            exposed_tool_names={"another_tool"},
        )
    )

    assert repeated.error is not None
    assert "It already succeeded in this run" in repeated.error.message


###############################################################################
def test_every_rejection_type_returns_the_uniform_feedback_block() -> None:
    async def handler(_arguments: _Input, _state: AgentRunState) -> dict[str, Any]:
        return {}

    def reject(_arguments: BaseModel, _state: AgentRunState) -> list[str]:
        return [
            "arguments.minmagnitude: number 15 is outside the valid range (maximum 10)."
        ]

    registry = ToolRegistry(runtime_registry=cast(Any, None))
    registry.register(_tool(handler, semantic_validator=reject))
    registry.register(_tool(handler, name="policy_tool"))
    exposed = {"test_tool", "policy_tool"}
    calls = {
        "tool_not_exposed": LLMToolCall(
            id="a", name="test_tool", arguments={"value": 1}
        ),
        "unknown_tool": LLMToolCall(id="b", name="invented_tool", arguments={}),
        "malformed_call": LLMToolCall(
            id="c", name="test_tool", arguments=None, parse_error="bad_json"
        ),
        "schema_validation": LLMToolCall(id="d", name="test_tool", arguments={"x": 1}),
        "semantic_validation": LLMToolCall(
            id="e", name="test_tool", arguments={"value": 1}
        ),
        "policy_rejection": LLMToolCall(
            id="f", name="policy_tool", arguments={"value": 1}
        ),
    }
    for error_code, call in calls.items():
        visible = {"other_tool"} if error_code == "tool_not_exposed" else exposed
        executor = ToolExecutor(
            tool_registry=registry,
            policy_engine=_Policy(False) if error_code == "policy_rejection" else None,
        )
        result = asyncio.run(
            executor.execute_tool(call, _state(), _budget(), exposed_tool_names=visible)
        )
        assert result.data is not None, error_code
        feedback = result.data
        assert feedback["error_code"] == error_code
        assert feedback["valid_tools"] == sorted(visible)
        assert feedback["allowed_next_actions"], error_code
        assert set(feedback) <= {
            "error_code",
            "issues",
            "valid_tools",
            "allowed_next_actions",
            "correction",
        }
    semantic_result = asyncio.run(
        ToolExecutor(tool_registry=registry).execute_tool(
            calls["semantic_validation"],
            _state(),
            _budget(),
            exposed_tool_names=exposed,
        )
    )
    assert semantic_result.data is not None
    issue = semantic_result.data["issues"][0]
    assert issue["code"] == "out_of_range"
    assert issue["path"] == "arguments.minmagnitude"
    assert "maximum 10" in issue["message"]
    assert any(
        "finish with an answer" in action
        for action in semantic_result.data["allowed_next_actions"]
    )


###############################################################################
def test_tool_budget_is_enforced_by_the_execution_boundary() -> None:
    async def handler(_arguments: _Input, _state: AgentRunState) -> dict[str, Any]:
        return {"ok": True}

    registry = ToolRegistry(runtime_registry=cast(Any, None))
    registry.register(_tool(handler))
    budget = _budget()
    budget.configure_limits(max_tool_calls=1)
    executor = ToolExecutor(tool_registry=registry)

    first = asyncio.run(
        executor.execute_tool(
            LLMToolCall(id="first", name="test_tool", arguments={"value": 1}),
            _state(),
            budget,
        )
    )

    assert first.status == "success"
    with pytest.raises(ExecutionBudgetExceeded) as error:
        asyncio.run(
            executor.execute_tool(
                LLMToolCall(id="second", name="test_tool", arguments={"value": 2}),
                _state(),
                budget,
            )
        )
    assert error.value.reason == "tool_budget_exhausted"
    assert budget.tool_calls == 1


###############################################################################
def test_schema_semantic_policy_and_timeout_failures_are_typed() -> None:
    async def handler(_arguments: _Input, _state: AgentRunState) -> dict[str, Any]:
        await asyncio.sleep(0.05)
        return {}

    def reject(_arguments: BaseModel, _state: AgentRunState) -> list[str]:
        return ["value is not allowed"]

    registry = ToolRegistry(runtime_registry=cast(Any, None))
    registry.register(_tool(handler, semantic_validator=reject))
    executor = ToolExecutor(tool_registry=registry, policy_engine=_Policy(False))

    schema_result = asyncio.run(
        executor.execute_tool(
            LLMToolCall(id="schema", name="test_tool", arguments={"unexpected": 1}),
            _state(),
            _budget(),
        )
    )
    policy_registry = ToolRegistry(runtime_registry=cast(Any, None))
    policy_registry.register(_tool(handler))
    policy_result = asyncio.run(
        ToolExecutor(
            tool_registry=policy_registry, policy_engine=_Policy(False)
        ).execute_tool(
            LLMToolCall(id="policy", name="test_tool", arguments={"value": 1}),
            _state(),
            _budget(),
        )
    )

    assert schema_result.error is not None
    assert schema_result.error.error_type == "schema_validation"
    assert schema_result.data is not None
    correction = schema_result.data["correction"]
    assert correction["tool_name"] == "test_tool"
    assert correction["canonical_arguments"] == {}
    assert correction["required"] == ["value"]
    assert correction["validation_errors"]
    assert policy_result.error is not None
    assert policy_result.error.error_type == "policy_rejection"

    coverage_result = asyncio.run(
        ToolExecutor(
            tool_registry=policy_registry,
            policy_engine=_Policy(
                False,
                reason="NOAA Radar only covers United States, so it has no data for Tokyo, Japan.",
                code="unavailable_coverage",
            ),
        ).execute_tool(
            LLMToolCall(id="coverage", name="test_tool", arguments={"value": 1}),
            _state(),
            _budget(),
        )
    )
    assert coverage_result.error is not None
    assert coverage_result.error.recovery == "request_user_input"

    alternative_state = _state()
    alternative_result = asyncio.run(
        ToolExecutor(
            tool_registry=policy_registry,
            policy_engine=_Policy(
                False, code="unavailable_coverage", alternative_id="global_radar"
            ),
        ).execute_tool(
            LLMToolCall(id="alternative", name="test_tool", arguments={"value": 1}),
            alternative_state,
            _budget(),
        )
    )
    assert alternative_result.error is not None
    assert alternative_result.error.recovery == "choose_alternate_tool"
    assert "global_radar" in alternative_state.capability_ids

    timeout_registry = ToolRegistry(runtime_registry=cast(Any, None))
    timeout_registry.register(_tool(handler))
    timeout_budget = _budget()
    timeout_result = asyncio.run(
        ToolExecutor(tool_registry=timeout_registry, timeout_seconds=0.01).execute_tool(
            LLMToolCall(id="timeout", name="test_tool", arguments={"value": 1}),
            _state(),
            timeout_budget,
        )
    )
    assert timeout_result.error is not None
    assert timeout_result.error.error_type == "timeout"
    assert [item.stage for item in timeout_budget.observations] == ["tool_execution"]

    map_registry = ToolRegistry(runtime_registry=cast(Any, None))
    map_registry.register(_tool(handler, name="apply_map_plan"))
    map_budget = _budget()
    map_budget.stage_limits["map_assembly"] = 0.01
    map_result = asyncio.run(
        ToolExecutor(tool_registry=map_registry, timeout_seconds=0.05).execute_tool(
            LLMToolCall(
                id="map-timeout", name="apply_map_plan", arguments={"value": 1}
            ),
            _state(),
            map_budget,
        )
    )
    assert map_result.error is not None
    assert map_result.error.error_type == "timeout"
    assert [item.stage for item in map_budget.observations] == ["map_assembly"]


###############################################################################
def test_unexpected_handler_failure_is_logged_with_context_but_not_exposed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def handler(_arguments: _Input, _state: AgentRunState) -> dict[str, Any]:
        raise RuntimeError("upstream rejected https://api.example/x?api_key=sk-secret")

    registry = ToolRegistry(runtime_registry=cast(Any, None))
    registry.register(_tool(handler))
    with caplog.at_level("ERROR", logger="server.services.agent.tool_executor"):
        result = asyncio.run(
            ToolExecutor(tool_registry=registry).execute_tool(
                LLMToolCall(id="call-9", name="test_tool", arguments={"value": 1}),
                _state(),
                _budget(),
            )
        )

    assert result.error is not None and result.error.code == "tool_execution_error"
    assert "sk-secret" not in result.error.message
    log = caplog.text
    for expected in (
        "stage=tool_execution",
        "run_id=request-1",
        "tool=test_tool",
        "call_id=call-9",
        "exception_type=RuntimeError",
        "Traceback",
        "in handler",
    ):
        assert expected in log
    assert "sk-secret" not in log and "api_key=<redacted>" in log


###############################################################################
def test_manifest_validation_correction_contains_bounded_applicable_schema() -> None:
    calls: list[int] = []

    async def handler(arguments: _Input, _state: AgentRunState) -> dict[str, Any]:
        calls.append(arguments.value)
        return {"value": arguments.value}

    manifest_schema = {
        "type": "object",
        "additionalProperties": False,
        "required": ["query"],
        "properties": {"query": {"type": "string", "minLength": 1}},
    }

    def reject(_arguments: BaseModel, _state: AgentRunState) -> list[str]:
        return ["arguments.query: required value is missing."]

    registry = ToolRegistry(runtime_registry=cast(Any, None))
    registry.register(
        _tool(
            handler,
            semantic_validator=reject,
            argument_schema_provider=lambda _arguments, _state: manifest_schema,
            input_model=_ManifestInput,
        )
    )
    result = asyncio.run(
        ToolExecutor(tool_registry=registry).execute_tool(
            LLMToolCall(
                id="manifest-schema",
                name="test_tool",
                arguments={
                    "value": 3,
                    "arguments": {"unexpected": "discard"},
                },
            ),
            _state(),
            _budget(),
        )
    )

    assert result.error is not None
    assert result.error.error_type == "semantic_validation"
    assert calls == []
    correction = result.data["correction"]  # type: ignore[index]
    assert correction["applicable_schema"] == manifest_schema
    assert correction["canonical_arguments"]["arguments"] == {}
    assert len(correction["validation_errors"]) == 1


###############################################################################
def test_execute_capability_accepts_route_temporal_hint() -> None:
    calls: list[ExecuteCapabilityInput] = []

    async def handler(
        arguments: ExecuteCapabilityInput, _state: AgentRunState
    ) -> dict[str, Any]:
        calls.append(arguments)
        return {"ok": True}

    registry = ToolRegistry(runtime_registry=cast(Any, None))
    registry.register(
        _tool(
            handler,
            name="execute_geospatial_capability",
            input_model=ExecuteCapabilityInput,
        )
    )
    result = asyncio.run(
        ToolExecutor(tool_registry=registry).execute_tool(
            LLMToolCall(
                id="temporal-hint",
                name="execute_geospatial_capability",
                arguments={
                    "capability_id": "openmeteo_weather_forecast",
                    "location_ref": "rome",
                    "operation": "forecast",
                    "temporal_mode": "current",
                },
            ),
            _state(),
            _budget(),
        )
    )

    assert result.status == "success"
    assert [item.temporal_mode for item in calls] == ["current"]


###############################################################################
def test_exclusive_radius_constraint_rejects_before_handler_execution() -> None:
    calls: list[int] = []
    manifest_schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "radius_m": {"type": "number", "exclusiveMinimum": 0},
        },
    }

    async def handler(
        _arguments: ExecuteCapabilityInput, _state: AgentRunState
    ) -> dict[str, Any]:
        calls.append(1)
        return {"ok": True}

    ###############################################################################
    class _CapabilityRegistry:
        # -------------------------------------------------------------------------
        def argument_schema(self, _capability_id: str) -> dict[str, Any]:
            return manifest_schema

        # -------------------------------------------------------------------------
        def execution_contract(self, _capability_id: str) -> dict[str, Any]:
            return {}

    def provide_schema(_arguments: BaseModel, _state: AgentRunState) -> dict[str, Any]:
        return manifest_schema

    def validate(arguments: BaseModel, _state: AgentRunState) -> list[str]:
        return _capability_semantic_validator(
            cast(ExecuteCapabilityInput, arguments),
            _state,
            capability_registry=cast(Any, _CapabilityRegistry()),
        )

    registry = ToolRegistry(runtime_registry=cast(Any, None))
    registry.register(
        _tool(
            handler,
            name="execute_geospatial_capability",
            semantic_validator=validate,
            argument_schema_provider=provide_schema,
            input_model=ExecuteCapabilityInput,
        )
    )
    result = asyncio.run(
        ToolExecutor(tool_registry=registry).execute_tool(
            LLMToolCall(
                id="exclusive-radius",
                name="execute_geospatial_capability",
                arguments={
                    "capability_id": "radius-test",
                    "arguments": {"radius_m": 0},
                },
            ),
            _state(),
            _budget(),
        )
    )

    assert result.error is not None
    assert result.error.error_type == "semantic_validation"
    assert result.error.validation_errors[0].path == "arguments.radius_m"
    assert "valid range (greater than 0)" in result.error.validation_errors[0].message
    assert calls == []


###############################################################################
@pytest.mark.asyncio
async def test_semantic_failure_is_reported_before_policy_or_handler() -> None:
    called = False

    async def handler(_arguments: _Input, _state: AgentRunState) -> dict[str, Any]:
        nonlocal called
        called = True
        return {}

    def reject(_arguments: BaseModel, _state: AgentRunState) -> list[str]:
        return ["bad value"]

    registry = ToolRegistry(runtime_registry=cast(Any, None))
    registry.register(_tool(handler, semantic_validator=reject))
    result = await ToolExecutor(
        tool_registry=registry,
        policy_engine=_Policy(True),
    ).execute_tool(
        LLMToolCall(id="semantic", name="test_tool", arguments={"value": 1}),
        _state(),
        _budget(),
    )

    assert result.error is not None
    assert result.error.error_type == "semantic_validation"
    assert called is False


###############################################################################
def test_handler_side_provider_rejection_receives_the_same_feedback_block() -> None:
    rejected = ToolResult(
        call_id="quake",
        tool_name="test_tool",
        status="failed",
        summary="rejected",
        data={"failure_class": "unsupported", "attempts": 1},
        error=ToolExecutionError(
            error_type="semantic_validation",
            code="provider_invalid_query",
            message="Earthquake ranges are limited to 366 days.",
            retryable=True,
            recovery="correct_arguments",
        ),
        metadata=ToolExecutionMetadata(duration_ms=0),
    )

    result = ToolExecutor._with_rejection_feedback(  # pyright: ignore[reportPrivateUsage]
        rejected,
        LLMToolCall(id="quake", name="test_tool", arguments={"value": 1}),
        _state(),
        {"test_tool", "other_tool"},
    )

    assert result.data is not None
    assert result.data["attempts"] == 1
    assert result.data["error_code"] == "provider_invalid_query"
    assert result.data["valid_tools"] == ["other_tool", "test_tool"]
    assert result.data["issues"][0]["code"] == "unsupported_by_provider"
    assert "limited to 366 days" in result.data["issues"][0]["message"]
    assert any(
        "states the limit" in action for action in result.data["allowed_next_actions"]
    )


###############################################################################
def test_invalid_transform_correction_is_untruncated_and_names_allowed_fields() -> None:
    from server.services.agent.tool_definitions import TransformEvidenceInput

    async def handler(_arguments: BaseModel, _state: AgentRunState) -> dict[str, Any]:
        return {}

    registry = ToolRegistry(runtime_registry=cast(Any, None))
    registry.register(
        _tool(
            handler,
            name="transform_evidence",
            input_model=TransformEvidenceInput,
        )
    )
    result = asyncio.run(
        ToolExecutor(tool_registry=registry).execute_tool(
            LLMToolCall(
                id="bad-sort",
                name="transform_evidence",
                arguments={
                    "evidence_refs": ["a"],
                    "operations": [{"op": "sort", "field": "x", "ascending": True}],
                },
            ),
            _state(),
            _budget(),
        )
    )

    correction = result.data["correction"]  # type: ignore[index]
    assert "[truncated]" not in str(correction)
    assert "schema" not in correction
    messages = [issue["message"] for issue in correction["validation_errors"]]
    assert any("descending" in message for message in messages)


###############################################################################
def test_correction_moves_a_misplaced_source_field_into_arguments() -> None:
    """Dropping it would suggest a different, unfiltered request."""

    async def handler(_arguments: _ManifestInput, _state: AgentRunState) -> dict:
        return {}

    registry = ToolRegistry(runtime_registry=cast(Any, None))
    registry.register(_tool(handler, input_model=_ManifestInput))
    result = asyncio.run(
        ToolExecutor(tool_registry=registry).execute_tool(
            LLMToolCall(
                id="misplaced",
                name="test_tool",
                arguments={"value": 3, "query": "church", "arguments": {"limit": 5}},
            ),
            _state(),
            _budget(),
        )
    )

    correction = result.data["correction"]  # type: ignore[index]
    assert correction["canonical_arguments"] == {
        "value": 3,
        "arguments": {"query": "church", "limit": 5},
    }
    assert "inside arguments" in correction["validation_errors"][0]["message"]

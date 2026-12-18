"""The messages a model call carries: context, working state and provider protocol."""

from __future__ import annotations

import json
from typing import Any, Literal

from server.common.typing import is_json_array, is_json_object
from server.domain.agent.capability_route import AgentRunState
from server.domain.agent.context import AgentContextView
from server.domain.agent.tool_result import (
    ModelObservation,
    ToolExecutionError,
    ToolExecutionMetadata,
    ToolResult,
)
from server.domain.llm.types import LLMResult, LLMToolCall
from server.prompts.agent import build_native_context_messages
from server.services.agent.context_assembler import select_pair_safe_messages
from server.services.agent.run_context import AgentLoopRequest


###############################################################################
def initial_messages(request: AgentLoopRequest) -> list[dict[str, Any]]:
    state = request.state
    return build_native_context_messages(
        current_user_message=state.user_message,
        recent_messages=state.recent_messages,
        active_directives=state.active_directives,
        task_state=state.task_state,
        map_memory=state.map_memory,
        summary=state.summary,
        relevant_tool_outcomes=state.relevant_tool_outcomes,
        render_observations=[
            item.model_dump(mode="json") for item in state.render_observations[-8:]
        ],
        policy_constraints=state.policy_constraints,
        context_selection={
            "included_message_ids": state.included_message_ids,
            "omitted_message_ids": state.omitted_message_ids,
            "summarized_through_turn_index": state.summarized_through_turn_index,
        },
    )


###############################################################################
def model_context_messages(
    request: AgentLoopRequest,
    messages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Rebuild semantic context while retaining provider protocol state."""

    state = request.state
    window = protocol_messages(messages)
    if not window and state.provider_continuation:
        window = protocol_messages([dict(item) for item in state.provider_continuation])
    # A result whose tool message is still in the protocol window is
    # already model-visible; repeat only results the window trimmed.
    answered = _protocol_result_call_ids(window)
    observations = [
        ModelObservation.from_tool_result(
            result,
            max_chars=min(request.max_tool_result_chars, 2048),
        ).model_dump(mode="json", exclude_none=True)
        for result in state.tool_results[-8:]
        if result.call_id not in answered
    ]
    view = AgentContextView.from_state(
        state,
        recent_observations=observations,
        render_observations=[
            item.model_dump(mode="json") for item in state.render_observations[-8:]
        ],
    )
    context = build_native_context_messages(
        current_user_message=state.user_message,
        recent_messages=state.recent_messages,
        active_directives=view.active_directives,
        task_state=view.task_state,
        map_memory=view.map_memory,
        summary=view.summary,
        relevant_tool_outcomes=view.relevant_tool_outcomes,
        recent_observations=view.recent_observations,
        render_observations=view.render_observations,
        policy_constraints=view.policy_constraints,
        context_selection=view.context_selection,
    )
    return [*context, *window]


###############################################################################
def protocol_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    protocol = [
        message
        for message in messages
        if (
            str(message.get("type") or "")
            in {"message", "reasoning", "function_call", "function_call_output"}
            or (message.get("role") == "assistant" and message.get("tool_calls"))
            or message.get("role") == "tool"
        )
    ]
    # The canonical native context carries durable semantic history.  Keep
    # only the latest provider protocol window here so Responses reasoning
    # and function-call items remain paired without pinning every historical
    # tool exchange forever.
    if any(message.get("google_content") for message in protocol):
        # Gemini validates every signature in the current tool-calling
        # turn. Run iteration/tool budgets bound this history; slicing a
        # window would discard required sequential continuation state.
        return protocol
    return select_pair_safe_messages(protocol, max_items=16)


###############################################################################
def _protocol_result_call_ids(messages: list[dict[str, Any]]) -> set[str]:
    ids: set[str] = set()
    for message in messages:
        if message.get("role") == "tool":
            value = message.get("tool_call_id")
        elif message.get("type") == "function_call_output":
            value = message.get("call_id")
        else:
            continue
        if isinstance(value, str) and value:
            ids.add(value)
    return ids


###############################################################################
def working_state_message(state: AgentRunState, limit: int) -> str:
    # Tool and render observations are already in the canonical context;
    # repeating them here would only spend input tokens.
    payload: dict[str, Any] = {
        "phase": state.phase.value,
        # The task ledger in the canonical context already lists every
        # obligation, and the declared route copy only repeats them.
        "goal": (
            state.goal.model_dump(mode="json", exclude={"obligations"})
            if state.goal is not None
            else None
        ),
        "completion_contract": (
            state.completion_contract.model_dump(mode="json")
            if state.completion_contract is not None
            else None
        ),
        "route": (
            state.route.model_dump(mode="json", exclude={"obligations"})
            if state.route
            else None
        ),
        "capability_ids": list(state.capability_ids),
        "excluded_capability_ids": list(state.excluded_capability_ids),
        "location_refs": sorted(state.location_refs),
        "evidence_refs": list(state.evidence_refs),
        "prepared_map": bool(state.prepared_map_session),
        "render_verified": state.render_verified,
        "render_attempts": state.render_attempts,
        "active_map_collection_revision": (
            state.active_map_session.overlay_collection.revision
            if state.active_map_session is not None
            else 0
        ),
    }
    # Evidence of earlier turns compatible with this goal: an identical
    # execute call is answered from it without a provider request.
    reusable = {
        item.task_id: item.evidence_refs
        for item in state.prior_tasks
        if item.kind == "data"
    }
    if reusable:
        payload["reusable_evidence"] = reusable
    serialized = json.dumps(payload, separators=(",", ":"), default=str)
    if len(serialized) <= max(256, limit):
        return serialized
    compact = dict(payload)
    compact["evidence_refs"] = list(state.evidence_refs[-8:])
    serialized = json.dumps(compact, separators=(",", ":"), default=str)
    if len(serialized) <= max(256, limit):
        return serialized
    minimal: dict[str, Any] = {
        "phase": state.phase.value,
        "goal": _compact_goal(state),
        "completion_contract": _compact_completion_contract(state),
        "route": _compact_route(state),
        "capability_ids": list(state.capability_ids[:12]),
        "location_refs": sorted(state.location_refs)[:12],
        "evidence_refs": list(state.evidence_refs[-8:]),
        "prepared_map": bool(state.prepared_map_session),
        "render_verified": state.render_verified,
        "render_attempts": state.render_attempts,
    }
    return json.dumps(minimal, separators=(",", ":"), default=str)


###############################################################################
def _compact_goal(state: AgentRunState) -> dict[str, Any] | None:
    if state.goal is None:
        return None
    return {
        "goal": state.goal.goal[:500],
        "task_mode": state.goal.task_mode,
        "presentation": state.goal.presentation,
        "operation": state.goal.operation,
        "location_mode": state.goal.location_mode,
        "analysis": state.goal.analysis.model_dump(mode="json")
        if state.goal.analysis
        else None,
        "target_ids": list(state.goal.target_ids[:16]),
        "temporal_scope": state.goal.temporal_scope,
        "spatial_scope": list(state.goal.spatial_scope[:16]),
        "filters": {
            str(key): value for key, value in list(state.goal.filters.items())[:16]
        },
    }


###############################################################################
def _compact_completion_contract(state: AgentRunState) -> dict[str, Any] | None:
    if state.completion_contract is None:
        return None
    return {
        "operation": state.completion_contract.operation,
        "data_requirement": state.completion_contract.data_requirement,
        "requirements": list(state.completion_contract.requirements[:16]),
        "location_required": state.completion_contract.location_required,
        "evidence_required": state.completion_contract.evidence_required,
        "map_preparation_required": state.completion_contract.map_preparation_required,
        "temporal_scope_required": state.completion_contract.temporal_scope_required,
        "spatial_scope_required": state.completion_contract.spatial_scope_required,
        "render_verification_required": state.completion_contract.render_verification_required,
        "render_verified": state.completion_contract.render_verified,
    }


###############################################################################
def _compact_route(state: AgentRunState) -> dict[str, Any] | None:
    if state.route is None:
        return None
    return {
        "primary_domain": state.route.primary_domain.value,
        "secondary_domains": [item.value for item in state.route.secondary_domains[:3]],
        "task_mode": state.route.task_mode,
        "presentation": state.route.presentation,
        "location_mode": state.route.location_mode,
        "analysis": state.route.analysis.model_dump(mode="json")
        if state.route.analysis
        else None,
        "capability_queries": list(state.route.capability_queries[:4]),
        "explicit_capability_ids": list(state.route.explicit_capability_ids[:8]),
        "operation": state.route.operation,
    }


###############################################################################
def assistant_and_tool_messages(result: LLMResult) -> list[dict[str, Any]]:
    if result.provider_continuation is not None:
        return [
            {
                "role": "assistant",
                "google_content": result.provider_continuation,
                "tool_calls": [
                    {
                        "id": call.id,
                        "name": call.name,
                        "arguments": call.arguments or {},
                    }
                    for call in result.tool_calls
                ],
            }
        ]
    raw_output = result.raw.get("output")
    if is_json_array(raw_output):
        protocol_items: list[dict[str, Any]] = []
        for item in raw_output:
            if not is_json_object(item):
                continue
            if str(item.get("type") or "") in {
                "message",
                "reasoning",
                "function_call",
            }:
                protocol_items.append(item)
        if protocol_items:
            # Responses-compatible providers require the returned
            # reasoning/function-call items to remain in the next input.
            # Keep them opaque to the native state and let the provider
            # adapter normalize them for its protocol.
            return protocol_items
    return [
        {
            "role": "assistant",
            "content": result.content or None,
            "tool_calls": [
                {
                    "id": call.id,
                    "name": call.name,
                    "arguments": call.arguments or {},
                }
                for call in result.tool_calls
            ],
        }
    ]


###############################################################################
def tool_result_messages(
    calls: list[LLMToolCall],
    results: list[ToolResult],
    *,
    max_chars: int = 4096,
) -> list[dict[str, Any]]:
    # Every model call needs exactly its own result.  Results may also
    # carry server-issued calls (discovery refresh, map recovery), and a
    # batch can be truncated by the per-step limit, so pair by call id.
    results_by_id = {result.call_id: result for result in results}
    messages: list[dict[str, Any]] = []
    for index, call in enumerate(calls):
        result = (
            results_by_id.get(call.id)
            if call.id
            else results[index]
            if index < len(results)
            else None
        )
        if result is None:
            result = failure_result(
                call,
                "tool_call_not_executed",
                "This tool call was not executed because the step exceeded "
                "its tool-call limit. Issue it again only if still needed.",
                recovery="replan",
            )
        messages.append(
            {
                "role": "tool",
                "tool_call_id": call.id,
                "name": call.name,
                "content": ModelObservation.from_tool_result(
                    result, max_chars=max_chars
                ).model_dump_json(exclude_none=True),
            }
        )
    return messages


###############################################################################
def failure_result(
    call: LLMToolCall,
    code: str,
    message: str,
    *,
    recovery: Literal[
        "correct_arguments",
        "retry_transport",
        "choose_alternate_tool",
        "replan",
        "request_user_input",
        "terminal",
    ],
    data: dict[str, Any] | None = None,
) -> ToolResult:
    return ToolResult(
        call_id=call.id or "repeated-call",
        tool_name=call.name,
        status="failed",
        summary=message,
        data=data,
        error=ToolExecutionError(
            error_type="state_conflict",
            code=code,
            message=message,
            retryable=False,
            recovery=recovery,
        ),
        metadata=ToolExecutionMetadata(duration_ms=0),
    )

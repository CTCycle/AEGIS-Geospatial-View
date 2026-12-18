"""The request, outcome and control operations shared by every stage of one run."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable
from dataclasses import dataclass, field
from typing import Any, Callable, Literal

from server.domain.agent.capability_route import AgentPhase, AgentRunState
from server.domain.agent.reliability import AgentExecutionBudget
from server.domain.agent.trace import AgentTraceEvent, TraceKind, redact_trace_value
from server.domain.agent.tool_result import ToolResult


###############################################################################
class AgentRunControlSignal(RuntimeError):
    """Internal stop signal for cancellation or version supersession."""

    # -------------------------------------------------------------------------
    def __init__(self, reason: Literal["cancelled", "superseded"]) -> None:
        self.reason = reason
        super().__init__(reason)


###############################################################################
@dataclass(frozen=True)
class AgentLoopRequest:
    provider: str
    model: str
    state: AgentRunState
    budget: AgentExecutionBudget
    context_profile_metadata: dict[str, Any] = field(
        default_factory=lambda: dict[str, Any]()
    )
    temperature: float = 0.2
    max_model_call_seconds: float = 120.0
    max_iterations: int = 40
    max_model_calls: int = 30
    max_tool_calls: int = 60
    max_state_transitions: int = 200
    simple_max_model_calls: int = 12
    simple_max_tool_calls: int = 20
    simple_max_state_transitions: int = 100
    max_parallel_tool_calls: int = 8
    max_consecutive_tool_failures: int = 5
    max_same_failed_fingerprint: int = 3
    max_route_corrections: int = 2
    max_validation_corrections: int = 4
    max_discovery_attempts: int = 4
    max_tool_result_chars: int = 16384
    max_no_progress_corrections: int = 3
    max_unproductive_steps: int = 5
    max_render_attempts: int = 5
    vision_policy: str = "disabled"
    vision_max_calls: int = 2
    max_output_tokens: int = 32768
    context_usage_callback: Callable[[dict[str, Any]], None] | None = None
    checkpoint_callback: Callable[[AgentRunState], Awaitable[None]] | None = None
    trace_callback: Callable[[AgentTraceEvent], Awaitable[None] | None] | None = None
    run_state_check: Callable[[], str | None] | None = None


###############################################################################
@dataclass(frozen=True)
class AgentLoopOutcome:
    final_text: str
    state: AgentRunState
    stopped_reason: Literal[
        "goal_satisfied",
        "awaiting_render",
        "clarification_required",
        "insufficient_evidence",
        "provider_error",
        "context_limit",
        "model_budget_exhausted",
        "tool_budget_exhausted",
        "transition_budget_exhausted",
        "run_deadline_exhausted",
        "iteration_budget_exhausted",
        "no_progress",
        "cancelled",
        "superseded",
        "failed",
        "render_recovery_exhausted",
    ]
    model_calls: int
    tool_results: list[ToolResult] = field(default_factory=lambda: list[ToolResult]())
    failure_category: str | None = None
    failure_detail: str | None = None
    # Set only when the loop suspends for a render handshake: whether the
    # browser should capture the rendered map for a vision-enabled model step.
    vision_capture_requested: bool = False


###############################################################################
def ensure_run_control(request: AgentLoopRequest) -> None:
    check = request.run_state_check
    if check is None:
        return
    signal = str(check() or "").strip().casefold()
    if signal in {"cancelled", "canceled", "cancel_requested"}:
        raise AgentRunControlSignal("cancelled")
    if signal in {"superseded", "superseded_by_steering", "stale"}:
        raise AgentRunControlSignal("superseded")


###############################################################################
def transition(
    state: AgentRunState,
    phase: AgentPhase,
    budget: AgentExecutionBudget | None = None,
    *,
    count: bool = True,
) -> None:
    previous = state.phase.value
    if state.phase is phase:
        return
    if count and budget is not None:
        budget.record_transition()
    state.phase = phase
    if count:
        state.transitions += 1
    state.transition_trace.append({"from": previous, "to": phase.value})


###############################################################################
async def checkpoint(request: AgentLoopRequest) -> None:
    """Persist a safe native state boundary when configured."""

    callback = request.checkpoint_callback
    if callback is None:
        return
    request.state.budget_snapshot = request.budget.snapshot()
    await callback(request.state)


###############################################################################
def grant_recovery_budget(request: AgentLoopRequest) -> None:
    """Give a simple run the complex budget once it must correct a tool call.

    The simple caps fit a clean trajectory; one invalid call would
    otherwise exhaust them before the model can apply the correction.
    """

    budget = request.budget
    if budget.run_profile != "simple":
        return
    budget.promote("complex")
    budget.configure_limits(
        max_model_calls=request.max_model_calls,
        max_tool_calls=request.max_tool_calls,
        max_state_transitions=request.max_state_transitions,
    )


###############################################################################
def _trace_sequence(state: AgentRunState) -> int:
    return max(
        1,
        len(state.transition_trace)
        + len(state.iteration_trace)
        + len(state.tool_trace)
        + len(state.model_trace),
    )


###############################################################################
async def emit_trace(
    request: AgentLoopRequest,
    kind: TraceKind,
    event_payload: dict[str, Any],
    **index: Any,
) -> None:
    """Deliver one operational event to the durable run sink, if wired."""

    callback = request.trace_callback
    if callback is None:
        return
    state = request.state
    payload, redactions = redact_trace_value(
        {
            "request_id": state.request_id,
            "conversation_id": state.conversation_id,
            "provider": request.provider,
            "model": request.model,
            **event_payload,
        }
    )
    fields: dict[str, Any] = {
        "iteration": max(1, state.current_iteration),
        "payload": payload,
        **index,
    }
    result = callback(
        AgentTraceEvent(
            kind=kind,
            run_id=state.run_id or state.request_id,
            run_version=state.run_version,
            sequence=_trace_sequence(state),
            redaction={"fields": redactions, "raw_payload_omitted": True},
            **fields,
        )
    )
    if inspect.isawaitable(result):
        await result

"""Single validation and execution boundary for native agent tools."""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Awaitable, Callable, Collection
from typing import Any, cast
from uuid import uuid4

from pydantic import BaseModel, ValidationError

from server.common.logging_handlers import log_unexpected_failure
from server.common.typing import is_json_object
from server.domain.agent.capability_route import AgentRunState
from server.domain.agent.reliability import (
    AgentExecutionBudget,
    ExecutionBudgetExceeded,
)
from server.domain.agent.trace import AgentTraceEvent, redact_trace_value
from server.services.agent.completion import CompletionEvaluator
from server.domain.agent.tool_result import (
    ToolExecutionError,
    ToolExecutionMetadata,
    ModelObservation,
    ToolResult,
    ValidationIssue,
)
from server.domain.agent.tools import RegisteredTool
from server.domain.llm.types import LLMToolCall
from server.services.agent.policy_engine import PolicyEngine
from server.services.agent.tool_registry import ToolRegistry

LOGGER = logging.getLogger(__name__)


# Some model lanes emit the concise discovery name even though the native
# registry intentionally exposes the descriptive canonical name. Normalize
# only this observed alias at execution time; it is not added to exposure or
# authorization policy.
MODEL_TOOL_NAME_ALIASES: dict[str, str] = {
    "discover_capabilities": "discover_geospatial_capabilities",
}


###############################################################################
class ToolExecutor:
    # -------------------------------------------------------------------------
    def __init__(
        self,
        *,
        tool_registry: ToolRegistry,
        policy_engine: PolicyEngine | None = None,
        timeout_seconds: float = 45.0,
        trace_callback: Callable[[AgentTraceEvent], Awaitable[None] | None]
        | None = None,
    ) -> None:
        self.tool_registry = tool_registry
        self.policy_engine = policy_engine
        self.timeout_seconds = max(0.01, float(timeout_seconds))
        self.trace_callback = trace_callback

    # -------------------------------------------------------------------------
    async def execute_tool(
        self,
        tool_call: LLMToolCall,
        state: AgentRunState,
        budget: AgentExecutionBudget,
        *,
        trace_callback: Callable[[AgentTraceEvent], Awaitable[None] | None]
        | None = None,
        iteration: int | None = None,
        task_id: str | None = None,
        exposed_tool_names: Collection[str] | None = None,
    ) -> ToolResult:
        call_id = tool_call.id or f"call_{uuid4().hex}"
        await self._emit_tool_selected(
            state,
            tool_call,
            call_id=call_id,
            iteration=iteration,
            task_id=task_id,
            callback=trace_callback or self.trace_callback,
        )
        canonical_name = MODEL_TOOL_NAME_ALIASES.get(tool_call.name)
        execution_tool_call = (
            LLMToolCall(
                id=tool_call.id,
                name=canonical_name,
                arguments=tool_call.arguments,
                parse_error=tool_call.parse_error,
            )
            if canonical_name is not None
            else tool_call
        )
        result = await self._execute_tool(
            execution_tool_call,
            state,
            budget,
            call_id=call_id,
            exposed_tool_names=exposed_tool_names,
        )
        result = self._with_rejection_feedback(
            result, execution_tool_call, state, exposed_tool_names
        )
        if result.tool_name in {
            "execute_geospatial_capability",
            "inspect_evidence",
            "transform_evidence",
        }:
            result.assessment = CompletionEvaluator.assess_evidence(state, result)
        if not any(item.call_id == result.call_id for item in state.tool_results):
            # The executor is the only application boundary that may publish a
            # normalized result.  The loop can still merge it idempotently when
            # it applies the observation to its state.
            state.tool_results.append(result)
        state.tool_trace.append(
            self._result_trace_payload(
                result,
                iteration=iteration,
                task_id=task_id,
            )
        )
        await self._emit_tool_result(
            state,
            result,
            iteration=iteration,
            task_id=task_id,
            callback=trace_callback or self.trace_callback,
        )
        return result

    # -------------------------------------------------------------------------
    async def _emit_tool_selected(
        self,
        state: AgentRunState,
        tool_call: LLMToolCall,
        *,
        call_id: str,
        iteration: int | None,
        task_id: str | None,
        callback: Callable[[AgentTraceEvent], Awaitable[None] | None] | None,
    ) -> None:
        arguments, redacted_fields = redact_trace_value(tool_call.arguments or {})
        redaction = {
            "policy": "trace-safe-v1",
            "applied": bool(redacted_fields),
            "fields": redacted_fields,
            "raw_payload_omitted": True,
        }
        payload = {
            "arguments": arguments,
            "parse_error": tool_call.parse_error,
            "redaction": redaction,
            "boundary": "tool_executor",
        }
        state.tool_trace.append(
            {
                "kind": "tool_selected",
                "call_id": call_id,
                "tool": tool_call.name,
                "tool_name": tool_call.name,
                "iteration": iteration,
                "task_id": task_id,
                "status": "selected",
                "arguments": arguments,
                "redaction": redaction,
                "boundary": "tool_executor",
            }
        )
        await self._emit_trace(
            AgentTraceEvent(
                kind="tool_selected",
                run_id=state.run_id or state.request_id,
                run_version=state.run_version,
                sequence=self._trace_sequence(state),
                iteration=iteration if iteration and iteration > 0 else None,
                task_id=task_id,
                call_id=call_id,
                tool_name=tool_call.name,
                redaction=redaction,
                payload=payload,
            ),
            callback,
        )

    # -------------------------------------------------------------------------
    async def _emit_tool_result(
        self,
        state: AgentRunState,
        result: ToolResult,
        *,
        iteration: int | None,
        task_id: str | None,
        callback: Callable[[AgentTraceEvent], Awaitable[None] | None] | None,
    ) -> None:
        payload = self._result_trace_payload(
            result,
            iteration=iteration,
            task_id=task_id,
        )
        redaction = dict(payload.get("redaction") or {})
        await self._emit_trace(
            AgentTraceEvent(
                kind="tool_result",
                run_id=state.run_id or state.request_id,
                run_version=state.run_version,
                sequence=self._trace_sequence(state),
                iteration=iteration if iteration and iteration > 0 else None,
                task_id=task_id,
                call_id=result.call_id,
                tool_name=result.tool_name,
                redaction=redaction,
                payload=payload,
            ),
            callback,
        )

    # -------------------------------------------------------------------------
    @staticmethod
    def _result_trace_payload(
        result: ToolResult,
        *,
        iteration: int | None,
        task_id: str | None,
    ) -> dict[str, Any]:
        observation = ModelObservation.from_tool_result(result, max_chars=4096)
        projected, result_fields = redact_trace_value(
            observation.result,
            path="$.result",
        )
        metadata, metadata_fields = redact_trace_value(
            result.metadata.model_dump(mode="json", exclude_none=True),
            path="$.metadata",
        )
        error, error_fields = redact_trace_value(
            result.error.model_dump(mode="json", exclude_none=True)
            if result.error is not None
            else None,
            path="$.error",
        )
        fields = list(dict.fromkeys([*result_fields, *metadata_fields, *error_fields]))
        redaction = {
            "policy": "trace-safe-v1",
            "applied": bool(fields),
            "fields": fields,
            "raw_payload_omitted": True,
        }
        return {
            "kind": "tool_result",
            "call_id": result.call_id,
            "tool": result.tool_name,
            "tool_name": result.tool_name,
            "iteration": iteration,
            "task_id": task_id,
            "status": result.status,
            "summary": result.summary[:1000],
            "semantic_outcome": result.semantic_outcome,
            "assessment": result.assessment.model_dump(mode="json")
            if result.assessment
            else None,
            "result": projected,
            "evidence_refs": list(dict.fromkeys(result.evidence_refs))[:16],
            "map_candidate_id": result.map_candidate_id,
            "metadata": metadata,
            "error": error,
            "recovery": result.error.recovery if result.error else None,
            "redaction": redaction,
            "boundary": "tool_executor",
        }

    # -------------------------------------------------------------------------
    async def _emit_trace(
        self,
        event: AgentTraceEvent,
        callback: Callable[[AgentTraceEvent], Awaitable[None] | None] | None,
    ) -> None:
        if callback is None:
            return
        emitted = callback(event)
        if inspect.isawaitable(emitted):
            await emitted

    # -------------------------------------------------------------------------
    @staticmethod
    def _trace_sequence(state: AgentRunState) -> int:
        return max(1, len(state.tool_trace))

    # -------------------------------------------------------------------------
    async def _execute_tool(
        self,
        tool_call: LLMToolCall,
        state: AgentRunState,
        budget: AgentExecutionBudget,
        *,
        call_id: str | None = None,
        exposed_tool_names: Collection[str] | None = None,
    ) -> ToolResult:
        started = time.perf_counter()
        call_id = call_id or tool_call.id or f"call_{uuid4().hex}"
        # Count every model-issued attempt, including malformed and rejected
        # calls.  The loop budget is an attempt budget, not only a successful
        # provider-execution budget.
        budget.ensure_available("tool_call")
        budget.record_tool_call()
        state.tool_calls += 1
        registered = self.tool_registry.get(tool_call.name)
        if (
            exposed_tool_names is not None
            and registered is not None
            and tool_call.name not in set(exposed_tool_names)
        ):
            return self._failure(
                call_id=call_id,
                tool_name=tool_call.name,
                started=started,
                error=ToolExecutionError(
                    error_type="tool_not_exposed",
                    code="tool_not_exposed",
                    message=(
                        f"Tool '{tool_call.name}' was not exposed for this model step."
                        + (
                            " It already succeeded in this run; continue from its result."
                            if any(
                                result.tool_name == tool_call.name
                                and result.status == "success"
                                for result in state.tool_results
                            )
                            else " If it depends on another call from this step, "
                            "issue it in the next step once that result is available."
                        )
                    ),
                    retryable=False,
                    recovery="choose_alternate_tool",
                ),
                data=self._feedback_data(
                    "tool_not_exposed", tool_call, state, exposed_tool_names
                ),
            )
        if tool_call.parse_error is not None or tool_call.arguments is None:
            return self._failure(
                call_id=call_id,
                tool_name=tool_call.name,
                started=started,
                error=ToolExecutionError(
                    error_type="malformed_call",
                    code=tool_call.parse_error or "arguments_missing",
                    message="The model returned malformed tool-call arguments.",
                    retryable=False,
                    recovery="correct_arguments",
                ),
                data=self._feedback_data(
                    "malformed_call",
                    tool_call,
                    state,
                    exposed_tool_names,
                    correction=self._correction_payload(tool_call, registered=None),
                ),
            )

        if registered is None:
            return self._failure(
                call_id=call_id,
                tool_name=tool_call.name,
                started=started,
                error=ToolExecutionError(
                    error_type="unknown_tool",
                    code="unknown_tool",
                    message=f"No tool named '{tool_call.name}' is exposed.",
                    retryable=False,
                    recovery="choose_alternate_tool",
                ),
                data=self._feedback_data(
                    "unknown_tool", tool_call, state, exposed_tool_names
                ),
            )

        try:
            arguments = registered.input_model.model_validate(tool_call.arguments)
        except ValidationError as exc:
            issues = [
                ValidationIssue(
                    path=".".join(str(part) for part in error.get("loc", ())) or "$",
                    code=str(error.get("type") or "invalid"),
                    message=_issue_message(registered.input_model, error),
                )
                for error in exc.errors()[:8]
            ]
            return self._failure(
                call_id=call_id,
                tool_name=tool_call.name,
                started=started,
                error=ToolExecutionError(
                    error_type="schema_validation",
                    code="invalid_arguments",
                    message="Tool arguments failed schema validation.",
                    retryable=False,
                    recovery="correct_arguments",
                    validation_errors=issues,
                ),
                data=self._feedback_data(
                    "schema_validation",
                    tool_call,
                    state,
                    exposed_tool_names,
                    issues=issues,
                    correction=self._correction_payload(
                        tool_call,
                        registered=registered,
                        validation_errors=issues,
                    ),
                ),
            )

        if registered.semantic_validator is not None:
            semantic_errors = registered.semantic_validator(arguments, state)
            if semantic_errors:
                issues = [
                    ValidationIssue(
                        path=_issue_path(str(message)),
                        code=(
                            OUT_OF_RANGE_CODE
                            if OUT_OF_RANGE_MARKER in str(message)
                            else "semantic_validation_failed"
                        ),
                        message=str(message),
                    )
                    for message in semantic_errors[:8]
                ]
                applicable_schema = None
                if registered.argument_schema_provider is not None:
                    try:
                        applicable_schema = registered.argument_schema_provider(
                            arguments, state
                        )
                    except Exception:
                        applicable_schema = None
                canonical_arguments = arguments.model_dump(
                    mode="json", exclude_none=True
                )
                if isinstance(applicable_schema, dict):
                    raw_properties_value: object = applicable_schema.get("properties")
                    raw_properties = (
                        raw_properties_value
                        if is_json_object(raw_properties_value)
                        else {}
                    )
                    if (
                        raw_properties
                        or applicable_schema.get("additionalProperties") is False
                    ):
                        nested = canonical_arguments.get("arguments")
                        if isinstance(nested, dict):
                            nested_arguments = cast(dict[str, Any], nested)
                            canonical_arguments["arguments"] = {
                                str(key): value
                                for key, value in nested_arguments.items()
                                if str(key) in raw_properties
                            }
                return self._failure(
                    call_id=call_id,
                    tool_name=tool_call.name,
                    started=started,
                    error=ToolExecutionError(
                        error_type="semantic_validation",
                        code="semantic_validation_failed",
                        message="Tool arguments failed semantic validation.",
                        retryable=False,
                        recovery="correct_arguments",
                        validation_errors=issues,
                    ),
                    data=self._feedback_data(
                        "semantic_validation",
                        tool_call,
                        state,
                        exposed_tool_names,
                        issues=issues,
                        correction=self._correction_payload(
                            tool_call,
                            registered=registered,
                            validation_errors=issues,
                            canonical_arguments=canonical_arguments,
                            applicable_schema=applicable_schema,
                        ),
                    ),
                )

        authorization = self._authorize(registered, arguments, state)
        if not authorization[0]:
            # A place outside a source's coverage is the user's call (another
            # source or another place) unless a covering source for the same
            # phenomenon exists: that one joins the shortlist and the model
            # uses it. Other rejections are the model's.
            policy_code = authorization[2].get("code")
            alternative_id = str(authorization[2].get("alternative_id") or "")
            if alternative_id:
                state.capability_ids = list(
                    dict.fromkeys([*state.capability_ids, alternative_id])
                )
            recovery = (
                "request_user_input"
                if policy_code == "unavailable_coverage" and not alternative_id
                else "choose_alternate_tool"
            )
            feedback = self._feedback_data(
                "policy_rejection", tool_call, state, exposed_tool_names
            )
            if alternative_id:
                feedback["substitution"] = {
                    "rejected_name": str(authorization[2].get("rejected_name") or ""),
                    "alternative_id": alternative_id,
                    "alternative_name": str(
                        authorization[2].get("alternative_name") or ""
                    ),
                    "coverage": str(authorization[2].get("region") or ""),
                }
            return self._failure(
                call_id=call_id,
                tool_name=tool_call.name,
                started=started,
                error=ToolExecutionError(
                    error_type="policy_rejection",
                    code="policy_rejection",
                    message=authorization[1] or "Tool call was rejected by policy.",
                    retryable=False,
                    recovery=recovery,
                ),
                data=feedback,
            )

        execution_stage = (
            "map_assembly" if tool_call.name == "apply_map_plan" else "tool_execution"
        )
        budget.ensure_available(execution_stage)
        timeout = budget.operation_timeout(
            execution_stage,
            requested_seconds=self.timeout_seconds,
        )
        try:
            with budget.observe(
                execution_stage,
                metadata={"tool": tool_call.name, "call_id": call_id},
            ):
                raw_result = await asyncio.wait_for(
                    registered.handler(arguments, state), timeout=timeout
                )
        except asyncio.TimeoutError:
            return self._failure(
                call_id=call_id,
                tool_name=tool_call.name,
                started=started,
                error=ToolExecutionError(
                    error_type="timeout",
                    code="tool_timeout",
                    message=f"Tool '{tool_call.name}' timed out.",
                    retryable=False,
                    recovery="replan",
                    timeout_origin="tool_executor",
                ),
            )
        except ExecutionBudgetExceeded:
            raise
        except Exception as exc:
            # Provider-specific failures are normalized by the capability
            # handler.  The outer boundary never exposes exception details.
            log_unexpected_failure(
                LOGGER,
                exc,
                stage="tool_execution",
                run_id=state.run_id or state.request_id,
                tool=tool_call.name,
                call_id=call_id,
            )
            return self._failure(
                call_id=call_id,
                tool_name=tool_call.name,
                started=started,
                error=ToolExecutionError(
                    error_type="internal_error",
                    code="tool_execution_error",
                    message=f"Tool '{tool_call.name}' failed during execution.",
                    retryable=False,
                    recovery="terminal",
                ),
            )

        try:
            result = registered.result_normalizer(raw_result, call_id)
        except Exception as exc:
            log_unexpected_failure(
                LOGGER,
                exc,
                stage="result_normalization",
                run_id=state.run_id or state.request_id,
                tool=tool_call.name,
                call_id=call_id,
            )
            return self._failure(
                call_id=call_id,
                tool_name=tool_call.name,
                started=started,
                error=ToolExecutionError(
                    error_type="invalid_tool_output",
                    code="invalid_tool_output",
                    message=f"Tool '{tool_call.name}' returned an invalid result.",
                    retryable=False,
                    recovery="terminal",
                ),
            )
        return result

    # -------------------------------------------------------------------------
    def _authorize(
        self,
        tool: RegisteredTool,
        arguments: BaseModel,
        state: AgentRunState,
    ) -> tuple[bool, str | None, dict[str, Any]]:
        """Return (allowed, reason, policy metadata: code and alternative)."""

        if self.policy_engine is not None:
            decision = self.policy_engine.authorize(tool, arguments, state)
            return decision.allowed, decision.reason, decision.metadata
        if state.route is not None:
            route_domains = {
                state.route.primary_domain,
                *state.route.secondary_domains,
            }
            if tool.domains and not tool.domains.intersection(route_domains):
                return False, "Tool is outside the validated capability route.", {}
        capability_id = getattr(arguments, "capability_id", None)
        if capability_id and capability_id in state.excluded_capability_ids:
            return (
                False,
                "Capability was excluded after a failed attempt in this run.",
                {},
            )
        if (
            capability_id
            and state.capability_ids
            and capability_id not in state.capability_ids
        ):
            return False, "Capability is outside the validated shortlist.", {}
        return True, None, {}

    # -------------------------------------------------------------------------
    @staticmethod
    def _failure(
        *,
        call_id: str,
        tool_name: str,
        started: float,
        error: ToolExecutionError,
        data: dict[str, Any] | None = None,
    ) -> ToolResult:
        duration_ms = max(0, int((time.perf_counter() - started) * 1000))
        return ToolResult(
            call_id=call_id,
            tool_name=tool_name,
            status="failed",
            summary=error.message,
            data=data,
            error=error,
            metadata=ToolExecutionMetadata(duration_ms=duration_ms),
        )

    # -------------------------------------------------------------------------
    @staticmethod
    def _with_rejection_feedback(
        result: ToolResult,
        tool_call: LLMToolCall,
        state: AgentRunState,
        exposed_tool_names: Collection[str] | None,
    ) -> ToolResult:
        """Give a handler-side rejection the same feedback block as the others.

        Capability handlers can reject a call that passed schema validation
        (for example a provider limit); the model must see the identical
        contract, with the provider's own explanation as the issue.
        """

        error = result.error
        if (
            result.status != "failed"
            or error is None
            or error.recovery != "correct_arguments"
            or (result.data is not None and "error_code" in result.data)
        ):
            return result
        data = dict(result.data or {})
        unsupported = data.get("failure_class") == "unsupported"
        issues = error.validation_errors or [
            ValidationIssue(
                path="$",
                code=UNSUPPORTED_CODE if unsupported else error.code,
                message=error.message,
            )
        ]
        data.update(
            build_rejection_feedback(
                error.code,
                tool_call.name,
                state,
                exposed_tool_names,
                issues=issues,
            )
        )
        return result.model_copy(update={"data": data})

    # -------------------------------------------------------------------------
    @staticmethod
    def _feedback_data(
        error_code: str,
        tool_call: LLMToolCall,
        state: AgentRunState,
        exposed_tool_names: Collection[str] | None,
        *,
        issues: list[ValidationIssue] | None = None,
        correction: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return build_rejection_feedback(
            error_code,
            tool_call.name,
            state,
            exposed_tool_names,
            issues=issues,
            correction=correction,
        )

    # -------------------------------------------------------------------------
    @staticmethod
    def _correction_payload(
        tool_call: LLMToolCall,
        *,
        registered: RegisteredTool | None,
        validation_errors: list[ValidationIssue] | None = None,
        canonical_arguments: dict[str, Any] | None = None,
        applicable_schema: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Return a bounded, executable correction for invalid arguments.

        The error object remains the typed source of truth.  This companion
        payload gives the model one stable retry shape and the exact exposed
        schema without replaying arbitrary malformed arguments or provider
        payloads into the next request.
        """

        schema: dict[str, Any] = {}
        if registered is not None:
            schema = registered.input_model.model_json_schema()
        raw_arguments = tool_call.arguments
        raw_properties: Any = schema.get("properties")
        properties: dict[str, Any] = (
            cast(dict[str, Any], raw_properties)
            if isinstance(raw_properties, dict)
            else {}
        )
        allowed: set[str] = set(properties)
        canonical: dict[str, Any]
        if canonical_arguments is not None:
            canonical = dict(canonical_arguments)
        elif isinstance(raw_arguments, dict):
            canonical = {
                str(key): value
                for key, value in raw_arguments.items()
                if not allowed or str(key) in allowed
            }
            # A source's own field written one level too high belongs in
            # ``arguments``; dropping it would suggest a different request.
            nested = canonical.get("arguments", {})
            if "arguments" in allowed and is_json_object(nested):
                misplaced = {
                    str(key): value
                    for key, value in raw_arguments.items()
                    if str(key) not in allowed
                }
                if misplaced:
                    canonical["arguments"] = {**misplaced, **nested}
        else:
            canonical = {}
        raw_required: Any = schema.get("required")
        required: list[str] = (
            [str(item) for item in cast(list[Any], raw_required)[:32]]
            if isinstance(raw_required, list)
            else []
        )
        payload = {
            "tool_name": tool_call.name,
            "retry": (
                "Fix the fields named in validation_errors and call the tool "
                "again; the full schema is in your tool definitions."
            ),
            "canonical_arguments": _bounded_correction_value(canonical, depth=0),
            "required": required,
            "validation_errors": [
                issue.model_dump(mode="json") for issue in (validation_errors or [])[:8]
            ],
        }
        if applicable_schema is not None:
            payload["applicable_schema"] = _bounded_correction_value(
                applicable_schema, depth=0, max_depth=12
            )
        return payload


###############################################################################
def _bounded_correction_value(value: Any, *, depth: int, max_depth: int = 4) -> Any:
    """Bound schemas and arguments before exposing them to a model retry."""

    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value[:500]
    if depth >= max_depth:
        return "[truncated]"
    if isinstance(value, dict):
        mapping: dict[str, Any] = cast(dict[str, Any], value)
        return {
            str(key): _bounded_correction_value(child, depth=depth + 1)
            for key, child in list(mapping.items())[:32]
        }
    if isinstance(value, list):
        items: list[Any] = cast(list[Any], value)
        return [
            _bounded_correction_value(child, depth=depth + 1) for child in items[:32]
        ]
    return str(value)[:500]


###############################################################################
def _allowed_fields(model: type[BaseModel], loc: tuple[Any, ...]) -> list[str]:
    """Return the field names of the sub-model a validation error location names."""

    root: dict[str, Any] = model.model_json_schema()
    definitions = cast(dict[str, Any], root.get("$defs") or {})

    def deref(node: Any) -> dict[str, Any]:
        current: Any = node
        while isinstance(current, dict) and isinstance(
            cast(dict[str, Any], current).get("$ref"), str
        ):
            name = str(cast(dict[str, Any], current)["$ref"]).rpartition("/")[2]
            current = definitions.get(name, {})
        return cast(dict[str, Any], current) if isinstance(current, dict) else {}

    def variants(node: dict[str, Any]) -> list[dict[str, Any]]:
        options = cast(list[Any], node.get("oneOf") or node.get("anyOf") or [])
        return [deref(option) for option in options]

    def props(node: dict[str, Any]) -> dict[str, Any]:
        return cast(dict[str, Any], node.get("properties") or {})

    node = deref(root)
    for part in loc[:-1]:
        if isinstance(part, int):
            node = deref(node.get("items"))
            continue
        properties = props(node)
        if part in properties:
            node = deref(properties[part])
            # Optional fields: take the single non-null variant.
            options = [item for item in variants(node) if item.get("type") != "null"]
            if len(options) == 1:
                node = options[0]
            continue
        # A discriminated-union tag: pick the variant whose constant matches.
        match = [
            item
            for item in variants(node)
            if any(
                isinstance(prop, dict)
                and cast(dict[str, Any], prop).get("const") == part
                for prop in props(item).values()
            )
        ]
        if len(match) != 1:
            return []
        node = match[0]
    return list(props(node))


###############################################################################
def _issue_message(model: type[BaseModel], error: Any) -> str:
    message = str(error.get("msg") or "Invalid tool argument.")
    if error.get("type") == "extra_forbidden":
        allowed = _allowed_fields(model, tuple(error.get("loc", ())))
        if allowed:
            message += f" Allowed fields: {', '.join(allowed)}."
            if "arguments" in allowed:
                message += " Fields of the source itself go inside arguments."
    return message


###############################################################################
def _issue_path(message: str) -> str:
    """Return the argument path a validator message starts with, else ``$``."""

    head, separator, _ = message.partition(": ")
    return head if separator and " " not in head else "$"


###############################################################################
def build_rejection_feedback(
    error_code: str,
    tool_name: str,
    state: AgentRunState,
    exposed_tool_names: Collection[str] | None,
    *,
    issues: list[ValidationIssue] | None = None,
    correction: dict[str, Any] | None = None,
    repeated: bool = False,
) -> dict[str, Any]:
    """Return the one compact feedback block every rejected call receives.

    The block is model-neutral: it names what was wrong, which tools are
    callable now, and the next actions the loop state still allows.
    """

    bounded_issues = [
        {"path": issue.path[:80], "code": issue.code, "message": issue.message[:240]}
        for issue in (issues or [])[:8]
    ]
    unsupported = any(item["code"] in UNSUPPORTED_CODES for item in bounded_issues)
    actions: list[str] = []
    if repeated:
        actions.append(
            f"change the arguments of '{tool_name}' materially, "
            "or call another tool from valid_tools"
        )
    elif error_code in {"tool_not_exposed", "unknown_tool", "policy_rejection"}:
        actions.append("call one of valid_tools")
    else:
        actions.append(
            f"retry '{tool_name}' with arguments inside the limit stated in issues"
            if unsupported
            else f"retry '{tool_name}' with corrected arguments"
        )
    if unsupported:
        actions.append(
            "otherwise finish with an answer that states the limit from issues "
            "and explains the limitation"
        )
    elif repeated or state.validation_corrections >= 1:
        actions.append("finish with an answer explaining the limitation")
    feedback: dict[str, Any] = {
        "error_code": error_code,
        "issues": bounded_issues,
        "valid_tools": sorted(set(exposed_tool_names or ()))[:16],
        "allowed_next_actions": actions,
    }
    if correction is not None:
        feedback["correction"] = correction
    return feedback


###############################################################################
# Semantic validators mark a value outside its declared bounds with this
# phrase; the loop then reports an impossible request, not a model error.
OUT_OF_RANGE_MARKER = "outside the valid range"
OUT_OF_RANGE_CODE = "out_of_range"
# A handler rejection whose cause the provider reports as unsupported.
UNSUPPORTED_CODE = "unsupported_by_provider"
UNSUPPORTED_CODES = frozenset({OUT_OF_RANGE_CODE, UNSUPPORTED_CODE})

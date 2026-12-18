"""Routing of a run: validation retries, route revision and capability refresh."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError

from server.common.identifiers import location_ref_matches, normalize_target_key
from server.common.typing import json_array, json_object
from server.domain.agent.capability_domains import CapabilityDomain
from server.domain.agent.capability_route import (
    AgentPhase,
    AgentRunState,
    CapabilityRoute,
    CompletionContract,
    RequestObligation,
    dropped_obligations,
    places_named_in,
    same_target,
    unrouted_obligations,
)
from server.domain.agent.reliability import (
    ExecutionBudgetExceeded,
)
from server.domain.agent.task_ledger import compatible_tasks, freshness_seconds
from server.domain.agent.tool_result import ToolResult
from server.domain.agent.trace import redact_trace_value
from server.domain.llm.types import (
    LLMResult,
    LLMToolCall,
)
from server.prompts.agent import (
    build_native_agent_system_prompt,
)
from server.prompts.capability_route import build_capability_route_prompt
from server.services.agent.capability_router import (
    ROUTE_COPIED_EXAMPLE,
    TEMPORAL_FILTER_UNPARSEABLE,
    CapabilityRouter,
    build_conversation_fallback_route,
    build_location_map_fallback_route,
)
from server.services.agent.model_client import (
    AgentProvider,
    ModelClient,
)
from server.services.agent.policy_engine import (
    route_allows_capability_execution,
)
from server.services.agent.run_context import (
    AgentLoopRequest,
    AgentRunControlSignal,
    emit_trace,
    ensure_run_control,
    transition,
)
from server.services.agent.run_obligations import (
    active_task_id,
    compile_native_goal,
)
from server.services.agent.stop_policy import (
    apply_result,
)
from server.services.agent.tool_executor import (
    ToolExecutor,
)
from server.services.agent.tool_registry import (
    ToolRegistry,
    route_target_location_available,
)
from server.services.llm.errors import (
    LLMProviderRequestError,
)

# Tools whose unavailability shows the route misread the request.
_ROUTE_DATA_TOOLS = frozenset(
    {
        "execute_geospatial_capability",
        "discover_geospatial_capabilities",
        "inspect_evidence",
        "transform_evidence",
    }
)


###############################################################################
def _route_mismatch(route: CapabilityRoute, results: list[ToolResult]) -> str | None:
    """Name concrete evidence that the route cannot express the request.

    A data tool the route's domain does not expose shows a wrong
    interpretation; argument errors and capability replans are the
    model's and the recovery loop's to handle and never revise the route.
    """

    for result in results:
        if (
            result.status == "failed"
            and result.error is not None
            and result.tool_name in _ROUTE_DATA_TOOLS
            and result.error.error_type == "tool_not_exposed"
        ):
            return (
                f"{result.tool_name}_unavailable_for_{route.primary_domain.value}_route"
            )
    return None


###############################################################################
def obligation_violation(
    state: AgentRunState,
) -> tuple[str, list[RequestObligation]] | None:
    """Check the compiled goal against the request before any tool runs.

    Every required obligation must map to the route, and a place already
    resolved in this conversation that the user names again must be one
    of the route's targets.  Returns a reason code with the obligations it
    concerns, or None when the route can carry the whole request.
    """

    goal = state.goal
    route = state.route
    if goal is None or route is None or goal.task_mode != "execute":
        return None
    violation = unrouted_obligations(goal, state.completion_requirements)
    if violation is not None or route.location_mode != "target" or not goal.target_ids:
        return violation
    omitted: list[RequestObligation] = []
    for key, name in places_named_in(state.user_message, state.location_refs):
        location = state.location_refs[key]
        normalized = normalize_target_key(name)
        if any(
            location_ref_matches(target, key, location.label)
            or same_target(target, name)
            or f" {normalized} " in f" {normalize_target_key(target)} "
            for target in goal.target_ids
        ):
            continue
        omitted.append(
            RequestObligation(
                id=f"location:{normalized.replace(' ', '-')}"[:200],
                kind="location",
                target_ids=[name],
            )
        )
    if omitted:
        return "known_place_missing_from_targets", omitted[:16]
    # "Remove that layer": an earlier turn's data subject is not a place.
    subjects = {
        normalize_target_key(item.variable)
        for item in state.prior_tasks
        if item.kind == "data" and item.variable
    }
    misread = [
        RequestObligation(
            id=f"location:{normalize_target_key(target).replace(' ', '-')}"[:200],
            kind="location",
            target_ids=[target],
        )
        for target in goal.target_ids
        if normalize_target_key(target) in subjects
        and not any(
            location_ref_matches(target, str(key), item.label)
            for key, item in state.location_refs.items()
        )
    ]
    if misread:
        return "prior_subject_used_as_place", misread[:16]
    return None


###############################################################################
def keep_data_obligation(
    state: AgentRunState, previous: CompletionContract | None
) -> None:
    """Never let a route revision drop the provider-data obligation.

    A revision repairs how the request is routed, not what it asks for; a
    revised route that cannot execute capabilities would otherwise let a
    bare location fit satisfy a request for data.
    """

    contract = state.completion_contract
    if (
        previous is None
        or contract is None
        or "required_data_retrieved" not in previous.requirements
        or "required_data_retrieved" in contract.requirements
    ):
        return
    state.completion_requirements = list(
        dict.fromkeys([*state.completion_requirements, "required_data_retrieved"])
    )
    state.completion_contract = contract.model_copy(
        update={
            "requirements": list(state.completion_requirements),
            "data_requirement": previous.data_requirement,
            "evidence_required": True,
            "data_obligations": list(previous.data_obligations),
        }
    )


###############################################################################
def _route_missing_call_instruction(call: Any, tool_name: str) -> str:
    if call is None:
        problem = f"No tool call was returned; reply only by calling {tool_name}."
    elif call.name != tool_name:
        problem = f"Unexpected tool {call.name}; call only {tool_name}."
    elif call.parse_error is not None:
        problem = f"The {tool_name} arguments were not valid JSON."
    else:
        problem = f"The {tool_name} call had no arguments."
    return f"{problem} Return one valid {tool_name} call matching the supplied schema."


###############################################################################
def _salvage_route(
    arguments: dict[str, Any], error: ValidationError
) -> CapabilityRoute | None:
    """Drop invalid optional route fields; required fields are never guessed.

    The one implied value is ``task_mode``: answer and clarify routes cannot
    present a map, so a map route that omits it can only execute.
    """

    if "task_mode" not in arguments and arguments.get("presentation") in {
        "map",
        "both",
    }:
        arguments = {**arguments, "task_mode": "execute"}
        try:
            return CapabilityRoute.model_validate(arguments)
        except ValidationError as exc:
            error = exc
    fields = CapabilityRoute.model_fields
    invalid = {str(item["loc"][0]) for item in error.errors() if item["loc"]}
    if not invalid or any(
        name in fields and fields[name].is_required() for name in invalid
    ):
        return None
    try:
        return CapabilityRoute.model_validate(
            {key: value for key, value in arguments.items() if key not in invalid}
        )
    except ValidationError:
        return None


###############################################################################
def bind_search_area(state: AgentRunState, route: CapabilityRoute) -> None:
    from server.services.agent.location_resolver import find_macro_region

    if route.location_mode != "search_area":
        return
    for ref in route.target_refs:
        location = find_macro_region(ref)
        if location is not None:
            state.location_refs[ref] = location


###############################################################################
def budget_profile(route: CapabilityRoute) -> str:
    if (
        route.analysis is not None
        or route.presentation in {"map", "both"}
        or route.secondary_domains
        or len(route.capability_queries) > 1
        or len(route.target_refs) > 1
        or route.primary_domain is CapabilityDomain.SPATIAL_ANALYSIS
    ):
        return "complex"
    return "simple"


###############################################################################
async def _revision_failed(
    request: AgentLoopRequest, record: dict[str, object], reason: str
) -> bool:
    """Record a failed revision call and let the run continue on its route."""

    record["outcome"] = "failed"
    record["failure_reason"] = redact_trace_value(reason[:200])[0]
    await emit_trace(request, "plan_revised", dict(record))
    return False


###############################################################################
async def _trace_route_attempt(
    request: AgentLoopRequest,
    attempt: int,
    status: str,
    *,
    revision: bool,
    details: dict[str, Any],
) -> None:
    await emit_trace(
        request,
        "stage",
        {
            "stage": "route_validation",
            "attempt": attempt + 1,
            "status": status,
            "revision": revision,
            **details,
        },
        iteration=None,
        tool_name="route_request",
    )


###############################################################################
@dataclass(frozen=True)
class RouteControl:
    """Route a request, repair its route, and keep the capability shortlist."""

    capability_router: CapabilityRouter
    tool_registry: ToolRegistry
    tool_executor: ToolExecutor
    model_client: ModelClient

    # -------------------------------------------------------------------------
    def fast_route(
        self, request: AgentLoopRequest
    ) -> tuple[None, str, CapabilityRoute] | None:
        """Skip the routing call for an unequivocal single-place display."""

        state = request.state
        capture_store = self.model_client.capture_store
        if (
            capture_store is not None
            and capture_store.attachment_for_run(state.run_id or state.request_id)
            is not None
        ):
            return None
        proposed = self.capability_router.fast_route(state.user_message)
        if proposed is None:
            return None
        decision = self.capability_router.validate_route(
            proposed,
            user_message=state.user_message,
            active_state=state,
        )
        if decision.status not in {"accepted", "discovery_required"}:
            return None
        state.capability_ids = list(decision.capability_ids)
        state.route_source = "fast"
        return None, "", decision.route

    # -------------------------------------------------------------------------
    async def route(
        self,
        request: AgentLoopRequest,
        provider: AgentProvider,
        messages: list[dict[str, Any]],
        revision: dict[str, object] | None = None,
    ) -> tuple[str | None, str, CapabilityRoute | None]:
        registered_route_tool = self.tool_registry.get("route_request")
        if registered_route_tool is None:
            return "Routing is unavailable for this request.", "provider_error", None
        route_tool = registered_route_tool.definition
        # The route call has its own instructions; the native tool-loop prompt
        # describes tools this call cannot use and would contradict them.
        native_prompt = build_native_agent_system_prompt()
        correction_messages = [
            {
                "role": "system",
                "content": build_capability_route_prompt()
                + "\n\nCurrent time: "
                + datetime.now(UTC).replace(microsecond=0).isoformat()
                + " (UTC).",
            },
            *(
                message
                for message in messages
                if message.get("content") != native_prompt
                # The routing call exposes only route_request: tool-call
                # history (and an assistant call whose results are not yet
                # appended) is a malformed request for chat-completion APIs.
                and not (
                    revision is not None
                    and (message.get("role") == "tool" or message.get("tool_calls"))
                )
            ),
        ]
        if revision is not None:
            correction_messages.append(
                {
                    "role": "user",
                    "content": json.dumps(
                        {
                            "route_revision": True,
                            "instruction": (
                                "The previous route could not run the requested "
                                "operation. Return one route_request call for the "
                                "latest user request whose domain exposes the tools "
                                "that operation needs; filtering or transforming data "
                                "is not a map-state change."
                            ),
                            # An obligation violation names its own instruction.
                            **revision,
                        },
                        separators=(",", ":"),
                    ),
                }
            )
        result: LLMResult | None = None
        for attempt in range(request.max_route_corrections + 1):
            result = await self.model_client.call(
                request,
                provider,
                correction_messages,
                [route_tool],
                tool_choice="required",
                budget_stage="route_request",
            )
            call = result.tool_calls[0] if result.tool_calls else None
            validation_errors: list[dict[str, str]] = []
            schema_errors: list[dict[str, str]] = []
            if (
                call is not None
                and call.name == route_tool.name
                and call.parse_error is None
                and call.arguments is not None
            ):
                try:
                    proposed = CapabilityRoute.model_validate(call.arguments)
                except ValidationError as exc:
                    proposed = (
                        _salvage_route(call.arguments, exc)
                        if attempt == request.max_route_corrections
                        else None
                    )
                    validation_errors = [
                        {
                            "field": ".".join(str(part) for part in error["loc"])
                            or "(root)",
                            "message": error["msg"],
                        }
                        for error in exc.errors()[:8]
                    ]
                    schema_errors = [
                        {
                            "field": ".".join(str(part) for part in error["loc"])
                            or "(root)",
                            "code": error["type"],
                        }
                        for error in exc.errors(
                            include_input=False, include_context=False
                        )[:8]
                    ]
                if proposed is not None:
                    decision = self.capability_router.validate_route(
                        proposed,
                        user_message=request.state.user_message,
                        active_state=request.state,
                    )
                    await _trace_route_attempt(
                        request,
                        attempt,
                        decision.status,
                        revision=revision is not None,
                        details={
                            "reason_codes": decision.reason_codes,
                            "schema_errors": schema_errors,
                        },
                    )
                    if decision.status in {"accepted", "discovery_required"}:
                        request.state.capability_ids = list(decision.capability_ids)
                        return None, "", decision.route
                    if decision.status == "clarification":
                        request.state.clarification_options = list(
                            decision.clarification_options
                        )
                        return (
                            decision.clarification_question
                            or "Which supported capability should I use?",
                            "clarification_required",
                            None,
                        )
                    if decision.status == "no_capability":
                        return (
                            "I could not find an enabled, available capability for that request.",
                            "insufficient_evidence",
                            None,
                        )
                    if decision.status == "rejected":
                        correction_messages.append(
                            {
                                "role": "user",
                                "content": json.dumps(
                                    {
                                        "route_rejected": True,
                                        "reason_codes": decision.reason_codes,
                                        "instruction": (
                                            "Return a corrected route_request call "
                                            "with the requested dates as ISO-8601 "
                                            "temporal_scope start_time_iso and "
                                            "end_time_iso, not in filters."
                                            if TEMPORAL_FILTER_UNPARSEABLE
                                            in decision.reason_codes
                                            else "Return a corrected route_request "
                                            "call whose target_refs and "
                                            "capability_queries come from the latest "
                                            "user request. The instruction examples "
                                            "are not part of it."
                                            if ROUTE_COPIED_EXAMPLE
                                            in decision.reason_codes
                                            else "Return a corrected route_request call "
                                            "that includes a clarification_question "
                                            "(and 2-5 clarification_options)."
                                            if "clarification_question_missing"
                                            in decision.reason_codes
                                            else "Return a corrected route_request call "
                                            "with no execution fields for answer or "
                                            "clarify task modes: primary_domain "
                                            "conversation, presentation text, and no "
                                            "target_refs, operation, location_mode, "
                                            "filters or temporal scope."
                                        ),
                                    },
                                    separators=(",", ":"),
                                ),
                            }
                        )
                        request.state.route_corrections = attempt + 1
                        continue
            await _trace_route_attempt(
                request,
                attempt,
                "invalid",
                revision=revision is not None,
                details={
                    "cause": (
                        "schema_validation"
                        if schema_errors
                        else "missing_tool_call"
                        if call is None
                        else "unexpected_tool"
                        if call.name != route_tool.name
                        else "malformed_arguments"
                        if call.parse_error is not None
                        else "missing_arguments"
                    ),
                    "schema_errors": schema_errors,
                    "finish_reason": result.finish_reason,
                },
            )
            request.state.route_corrections = attempt + 1
            correction_messages.append(
                {
                    "role": "user",
                    "content": (
                        json.dumps(
                            {
                                "route_invalid": True,
                                "errors": validation_errors,
                                "instruction": (
                                    "Return one corrected route_request call "
                                    "matching the supplied schema."
                                ),
                            },
                            separators=(",", ":"),
                        )
                        if validation_errors
                        else _route_missing_call_instruction(call, route_tool.name)
                    ),
                }
            )
        fallback = build_location_map_fallback_route(request.state.user_message)
        if (
            fallback is None
            and result is not None
            and not result.tool_calls
            and (result.content or "").strip()
        ):
            # The model answered in plain text instead of calling route_request.
            fallback = build_conversation_fallback_route()
        if fallback is not None:
            decision = self.capability_router.validate_route(
                fallback,
                user_message=request.state.user_message,
                active_state=request.state,
            )
            if decision.status in {"accepted", "discovery_required"}:
                request.state.capability_ids = list(decision.capability_ids)
                request.state.route_source = "fallback"
                return None, "", decision.route
        return None, "", None

    # -------------------------------------------------------------------------
    async def revise_route(
        self,
        request: AgentLoopRequest,
        provider: AgentProvider,
        messages: list[dict[str, Any]],
        route: CapabilityRoute,
        calls: list[LLMToolCall],
        results: list[ToolResult],
        *,
        reason: str | None = None,
        missing: list[RequestObligation] | None = None,
    ) -> bool:
        """Revise the route once per run when it cannot express the request.

        The reason is either a tool result that showed the route was wrong or
        a pre-tool obligation violation (``reason`` with the ``missing``
        obligations).  Completed evidence stays in the run state; only the
        route, goal and contract are recompiled.  A revision that drops a
        required obligation of the prior goal is rejected and the prior route
        stays.  Every attempt is traced old to new.
        """

        state = request.state
        reason = reason or _route_mismatch(route, results)
        if reason is None or state.route_revisions:
            return False
        previous = route.model_dump(mode="json", exclude_defaults=True)
        # Recorded before the call so a failed attempt is never retried.
        record: dict[str, object] = {"reason": reason, "previous_route": previous}
        revision: dict[str, object] = {"reason": reason, "previous_route": previous}
        if missing:
            record["missing_obligations"] = [item.id for item in missing]
            revision["missing_obligations"] = [
                item.model_dump(mode="json", exclude_defaults=True) for item in missing
            ]
            revision["instruction"] = (
                "The target_refs in missing_obligations name the data subject of an "
                "earlier request, not a place. Return one route_request call whose "
                "target_refs are only the places the latest user message asks for; "
                "existing map layers are edited through the map state."
                if reason == "prior_subject_used_as_place"
                else "The previous route does not cover every part of the latest user "
                "request listed in missing_obligations. Return one route_request "
                "call whose target_refs, domains, analysis and presentation cover "
                "all of them, and list every part in obligations."
            )
        state.route_revisions.append(record)
        # Routing may replace the shortlist; a rejected revision restores it.
        prior_capability_ids = list(state.capability_ids)
        prior_route_source = state.route_source
        try:
            _, _, revised = await self.route(
                request,
                provider,
                messages,
                revision=revision,
            )
        except AgentRunControlSignal, asyncio.CancelledError, ExecutionBudgetExceeded:
            raise
        except LLMProviderRequestError as exc:
            if exc.timeout_origin == "application_deadline":
                raise
            return await _revision_failed(
                request, record, exc.code or type(exc).__name__
            )
        except Exception as exc:
            # The revision is an optional repair; the original route stands.
            return await _revision_failed(
                request, record, f"{type(exc).__name__}: {str(exc)[:160]}"
            )
        if revised is None:
            record["outcome"] = "unchanged"
            return False
        prior = (
            state.route,
            state.goal,
            state.completion_contract,
            list(state.completion_requirements),
            dict(state.task_state),
        )
        prior_obligations = (
            list(state.goal.obligations) if state.goal is not None else []
        )
        if reason == "prior_subject_used_as_place":
            # The misread targets were never part of the request.
            misread = {target for item in missing or [] for target in item.target_ids}
            prior_obligations = [
                item.model_copy(
                    update={
                        "target_ids": [t for t in item.target_ids if t not in misread]
                    }
                )
                for item in prior_obligations
                if not (item.kind == "location" and set(item.target_ids) <= misread)
            ]
        state.route = revised
        compile_native_goal(
            state,
            revised,
            requests_entities=self.capability_router.requests_catalog_entities(
                state.user_message
            ),
            servable_queries=self.capability_router.capability_registry.servable_queries,
        )
        record["revised_route"] = revised.model_dump(mode="json", exclude_defaults=True)
        dropped = dropped_obligations(
            prior_obligations, state.goal.obligations if state.goal is not None else []
        )
        if dropped:
            # A revision repairs how the request is routed, never what it asks.
            (
                state.route,
                state.goal,
                state.completion_contract,
                state.completion_requirements,
                state.task_state,
            ) = prior
            state.capability_ids = prior_capability_ids
            state.route_source = prior_route_source
            record["outcome"] = "rejected"
            record["dropped_obligations"] = [item.id for item in dropped]
            await emit_trace(request, "plan_revised", dict(record))
            return False
        self._forgive_route_rejections(state, calls, results)
        bind_search_area(state, revised)
        record["outcome"] = "revised"
        await self.refresh_capabilities_after_location(request, state, [])
        await emit_trace(request, "plan_revised", dict(record))
        return True

    # -------------------------------------------------------------------------
    def _forgive_route_rejections(
        self,
        state: AgentRunState,
        calls: list[LLMToolCall],
        results: list[ToolResult],
    ) -> None:
        """Do not charge the revised route for calls the old route rejected.

        A tool the old route did not expose says the route was wrong, not the
        model.  The batch that triggered the revision is removed from the
        correction, consecutive-failure and repeat counters so the model
        starts the revised route with its full budget.
        """

        rejected = [
            call
            for call, result in zip(calls, results, strict=False)
            if result.status == "failed"
            and result.error is not None
            and result.error.error_type == "tool_not_exposed"
        ]
        for call in rejected:
            fingerprint = self.tool_registry.fingerprint(call)
            remaining = state.failed_fingerprints.get(fingerprint, 0) - 1
            if remaining > 0:
                state.failed_fingerprints[fingerprint] = remaining
            else:
                state.failed_fingerprints.pop(fingerprint, None)
        if rejected and all(result.status == "failed" for result in results):
            state.validation_corrections = max(0, state.validation_corrections - 1)
            state.consecutive_tool_failures = max(
                0, state.consecutive_tool_failures - 1
            )

    # -------------------------------------------------------------------------
    async def downgrade_unrenderable_route(
        self,
        request: AgentLoopRequest,
        route: CapabilityRoute,
        results: list[ToolResult],
    ) -> bool:
        """Answer in text when only non-rendering sources match a text-and-map route.

        Discovery names the sources that match once map rendering is relaxed.
        For a ``both`` route the text answer is still wanted, so the route drops
        to ``text`` and those sources become selectable; a ``map`` route keeps
        its rendering requirement.
        """

        state = request.state
        if route.presentation != "both" or state.route is not route:
            return False
        alternatives: list[str] = []
        for result in results:
            if result.tool_name != "discover_geospatial_capabilities":
                continue
            diagnostics = json_object(json_object(result.data).get("diagnostics"))
            for item in json_array(diagnostics.get("unmet_constraints")):
                unmet = json_object(item)
                if unmet.get("constraint") != "map_rendering":
                    continue
                for entry in json_array(unmet.get("alternatives")):
                    identifier = json_object(entry).get("id")
                    if identifier:
                        alternatives.append(str(identifier))
        if not alternatives:
            return False
        previous = route.model_dump(mode="json", exclude_defaults=True)
        revised = route.model_copy(update={"presentation": "text"})
        state.route = revised
        previous_contract = state.completion_contract
        compile_native_goal(
            state,
            revised,
            requests_entities=self.capability_router.requests_catalog_entities(
                state.user_message
            ),
            servable_queries=self.capability_router.capability_registry.servable_queries,
        )
        keep_data_obligation(state, previous_contract)
        state.capability_ids = list(
            dict.fromkeys([*state.capability_ids, *alternatives])
        )[:12]
        await emit_trace(
            request,
            "plan_revised",
            {
                "reason": "text_only_capability_available",
                "previous_route": previous,
                "outcome": "revised",
            },
        )
        return True

    # -------------------------------------------------------------------------
    def narrow_prior_tasks(self, state: AgentRunState) -> None:
        """Keep only the ledger tasks the compiled goal may reuse."""

        if state.goal is None or not state.prior_tasks:
            return
        registry = self.capability_router.capability_registry
        state.prior_tasks = compatible_tasks(
            state.prior_tasks,
            state.goal,
            freshness=lambda capability_id: freshness_seconds(
                registry.get_capability(capability_id) if capability_id else None
            ),
            now=datetime.now(UTC),
        )

    # -------------------------------------------------------------------------
    async def refresh_capabilities_after_location(
        self,
        request: AgentLoopRequest,
        state: AgentRunState,
        results: list[ToolResult],
    ) -> ToolResult | None:
        """Refresh the validated shortlist without spending a model turn."""

        route = state.route
        if (
            route is None
            or route.task_mode != "execute"
            or route.location_mode == "none"
            or (
                route.primary_domain
                in {CapabilityDomain.MAP_RENDERING, CapabilityDomain.MAP_STATE}
                and not route.secondary_domains
            )
            # A route that can neither execute a capability nor owes a
            # discovery has no use for a shortlist; searching with its
            # operation only reports a catalog miss the request never had.
            or not (
                route_allows_capability_execution(route)
                or "capabilities_discovered" in state.completion_requirements
            )
            or state.capability_ids
            or not (
                (
                    route.location_mode == "search_area"
                    and route_target_location_available(state)
                )
                or any(
                    result.tool_name == "resolve_geospatial_location"
                    and result.status == "success"
                    for result in results
                )
            )
        ):
            return None
        registered = self.tool_registry.get("discover_geospatial_capabilities")
        if registered is None:
            return None
        tool_limit = request.budget.max_tool_calls or request.max_tool_calls
        if state.tool_calls >= tool_limit:
            return None
        refresh_key = json.dumps(
            [sorted(state.location_refs), sorted(state.excluded_capability_ids)],
            separators=(",", ":"),
        )
        if refresh_key in state.discovery_refresh_keys:
            # The same places and exclusions yield the same shortlist.
            return None
        state.discovery_refresh_keys = [*state.discovery_refresh_keys, refresh_key][
            -16:
        ]
        call = LLMToolCall(
            id=f"server-discovery-refresh-{state.request_id}-{state.discovery_attempts + 1}",
            name="discover_geospatial_capabilities",
            arguments={"limit": 12},
        )
        ensure_run_control(request)
        state.discovery_attempts += 1
        transition(state, AgentPhase.VALIDATE_ACTION, request.budget)
        result = await self.tool_executor.execute_tool(
            call,
            state,
            request.budget,
            trace_callback=request.trace_callback,
            iteration=max(1, state.current_iteration),
            task_id=active_task_id(state),
            exposed_tool_names={"discover_geospatial_capabilities"},
        )
        ensure_run_control(request)
        transition(state, AgentPhase.NORMALIZE_RESULT, request.budget)
        apply_result(state, result)
        return result

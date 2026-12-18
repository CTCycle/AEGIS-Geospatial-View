"""What a run owes the user: its compiled goal, open requirements and task ledger."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Callable

from server.domain.agent.capability_route import (
    AgentGoal,
    AgentRunState,
    AgentTask,
    AgentTaskState,
    AgentTemporalScope,
    CapabilityRoute,
    CompletionStatus,
    CompletionContract,
    CompletionRequirementKind,
    CompletionRequirement,
    TaskStatus,
    derive_request_obligations,
)
from server.domain.agent.presentation_contract import CompletionSummary
from server.domain.agent.map_plan import is_mark_locations_operation
from server.domain.agent.capability_domains import CapabilityDomain
from server.services.agent.capability_router import is_location_only_map_request
from server.services.agent.completion import (
    CompletionEvaluator,
    build_completion_summary,
    requested_transform_unmet,
    unmarked_route_targets,
)
from server.services.agent.policy_engine import (
    is_text_location_lookup,
    route_allows_capability_execution,
)
from server.services.agent.tool_registry import (
    analysis_complete,
    route_target_location_available,
)

# Tools whose results can move each completion requirement. Scope checks are
# judged on evidence, so only evidence-producing tools can close them.
_SCOPE_EVIDENCE_TOOLS = frozenset(
    {"execute_geospatial_capability", "inspect_evidence", "transform_evidence"}
)

DISCOVERY_TOOLS = frozenset(
    {"discover_geospatial_capabilities", "discover_geospatial_provider_layers"}
)

REQUIREMENT_TOOLS: dict[str, frozenset[str]] = {
    "location_resolved": frozenset({"resolve_geospatial_location"}),
    "search_area_bound": frozenset({"resolve_geospatial_location"}),
    "capabilities_discovered": DISCOVERY_TOOLS,
    "result_locations_derived": frozenset({"transform_evidence"}),
    "requested_transform_applied": frozenset({"transform_evidence"}),
    "measurement_computed": frozenset({"measure_geospatial"}),
    "evidence_inspected": frozenset({"inspect_evidence"}),
    "required_data_retrieved": _SCOPE_EVIDENCE_TOOLS,
    "temporal_scope_applied": _SCOPE_EVIDENCE_TOOLS | {"apply_map_plan"},
    "spatial_scope_applied": _SCOPE_EVIDENCE_TOOLS | {"apply_map_plan"},
    "map_candidate_prepared": frozenset({"apply_map_plan"}),
    "locations_marked": frozenset({"apply_map_plan"}),
    "render_verified": frozenset({"apply_map_plan"}),
}


###############################################################################
def compile_native_goal(
    state: AgentRunState,
    route: CapabilityRoute,
    *,
    requests_entities: bool = False,
    servable_queries: Callable[[Sequence[str]], list[str]] | None = None,
) -> None:
    route_temporal_scope = route.temporal_scope.model_dump(mode="json")
    route_has_temporal_scope = (
        any(
            route_temporal_scope.get(key)
            for key in (
                "reference_time_iso",
                "start_time_iso",
                "end_time_iso",
            )
        )
        or route_temporal_scope.get("mode") != "none"
        or any(
            route_temporal_scope.get(key) not in {None, "none", ""}
            for key in ("granularity", "aggregation")
        )
    )
    operation = route.operation or route.primary_domain.value
    spatial_target_refs = (
        route.spatial_scope.target_refs if route.spatial_scope is not None else []
    )
    target_ids = list(
        dict.fromkeys(
            str(item).strip()
            for item in [*route.target_refs, *spatial_target_refs]
            if str(item).strip()
        )
    )
    temporal_scope = route_temporal_scope if route_has_temporal_scope else {}
    target_requirements = [
        requirement.model_copy(
            update={
                "temporal_scope": (
                    requirement.temporal_scope
                    if requirement.temporal_scope is not None
                    and requirement.temporal_scope != AgentTemporalScope()
                    else route.temporal_scope
                    if route_has_temporal_scope
                    else None
                ),
                "spatial_scope": requirement.spatial_scope or route.spatial_scope,
            }
        )
        for requirement in route.target_requirements
    ]
    per_target_temporal = any(
        requirement.temporal_scope is not None
        and requirement.temporal_scope != AgentTemporalScope()
        for requirement in target_requirements
    )
    spatial_scope = (
        [route.spatial_scope.model_dump(mode="json")]
        if route.spatial_scope is not None
        else []
    )
    filters = dict(route.filters)
    requirements: list[str] = []
    if route.location_mode != "none":
        requirements.append(
            "search_area_bound"
            if route.location_mode == "search_area"
            else "location_resolved"
        )
    text_evidence_inspection_only = (
        route.task_mode == "execute"
        and route.presentation == "text"
        and operation == "inspect_evidence"
    )
    # Ranking records already retrieved ("which of those was the deepest?")
    # is answered by inspecting them; it derives no new result locations.
    if route.requires_geometry or (
        route.analysis is not None and not text_evidence_inspection_only
    ):
        requirements.append("result_locations_derived")
    route_domains = {route.primary_domain, *route.secondary_domains}
    text_location_resolution_only = is_text_location_lookup(route)
    # Provider data is only an obligation where the route may execute
    # capabilities; otherwise the contract could never be satisfied.
    data_route = route_allows_capability_execution(route)
    capability_discovery_only = operation == "discover_available_map_data"
    # Distance, bearing, extent or country-of questions about places are
    # answered by deterministic measurement, never by a model estimate.
    measurement_route = (
        route.task_mode == "execute"
        and route.analysis is None
        and not route.requires_geometry
        and route.location_mode != "none"
        and route.primary_domain
        in {CapabilityDomain.SPATIAL_ANALYSIS, CapabilityDomain.ROUTING}
        and CapabilityDomain.DATA_RETRIEVAL not in route_domains
    )
    requires_provider_data = (
        route.task_mode == "execute"
        and data_route
        and not measurement_route
        and not text_location_resolution_only
        and not text_evidence_inspection_only
        and not capability_discovery_only
        and not is_location_only_map_request(
            state.user_message, route, requests_entities=requests_entities
        )
        # A geometry derived only from resolved places ("a 10 km buffer
        # around Rome") asks for no provider data at all.
        and not (route.requires_geometry and not route.capability_queries)
    )
    if measurement_route:
        requirements.append("measurement_computed")
    if requires_provider_data:
        requirements.append("required_data_retrieved")
    elif route.task_mode == "execute" and capability_discovery_only:
        requirements.append("capabilities_discovered")
    elif text_evidence_inspection_only:
        requirements.append("evidence_inspected")
    # A place's coordinates carry no data a time window could be checked in.
    temporal_scope_needed = not text_location_resolution_only and (
        per_target_temporal
        or bool(
            route_has_temporal_scope
            and temporal_scope
            and (
                temporal_scope.get("mode") != "none"
                or temporal_scope.get("start_time_iso") is not None
                or temporal_scope.get("end_time_iso") is not None
                or temporal_scope.get("reference_time_iso") is not None
            )
        )
    )
    if route.task_mode == "execute" and temporal_scope_needed:
        requirements.append("temporal_scope_applied")
    if (
        route.task_mode == "execute"
        and route.spatial_scope is not None
        and not capability_discovery_only
    ):
        requirements.append("spatial_scope_applied")
    if route.presentation in {"map", "both"}:
        requirements.append("map_candidate_prepared")
        if is_mark_locations_operation(route.operation):
            requirements.append("locations_marked")
    state.completion_requirements = list(dict.fromkeys(requirements))
    data_obligations = (
        (servable_queries or list)(list(dict.fromkeys(route.capability_queries))[:4])
        if requires_provider_data and len(route.capability_queries) > 1
        else []
    )
    state.goal = AgentGoal(
        goal=state.user_message,
        task_mode=route.task_mode,
        presentation=route.presentation,
        operation=operation,
        location_mode=route.location_mode,
        analysis=route.analysis,
        geometry_operations=list(route.geometry_operations),
        target_ids=target_ids,
        temporal_scope=temporal_scope,
        spatial_scope=spatial_scope,
        target_requirements=target_requirements,
        filters=filters,
        obligations=derive_request_obligations(
            route,
            target_ids=target_ids,
            target_requirements=target_requirements,
            requirements=state.completion_requirements,
            data_variables=data_obligations,
        ),
    )
    state.completion_contract = CompletionContract(
        operation=operation,
        data_requirement=("provider_data" if requires_provider_data else "none"),
        requirements=list(state.completion_requirements),
        location_required=route.location_mode != "none",
        evidence_required="required_data_retrieved" in state.completion_requirements,
        data_obligations=data_obligations,
        map_preparation_required="map_candidate_prepared"
        in state.completion_requirements,
        temporal_scope_required=temporal_scope_needed,
        spatial_scope_required=bool(spatial_scope) and not capability_discovery_only,
        render_verification_required=route.presentation in {"map", "both"},
        render_verified=state.render_verified,
    )
    _initialize_task_state_for_route(state, route)


###############################################################################
def _initialize_task_state_for_route(
    state: AgentRunState,
    route: CapabilityRoute,
) -> None:
    requirements = list(state.completion_requirements)
    goal = state.goal
    target_ids = list(goal.target_ids) if goal is not None else []
    compound = bool(
        len(requirements) > 1
        or len(target_ids) > 1
        or route.secondary_domains
        or len(route.capability_queries) > 1
    )
    raw = dict(state.task_state)
    typed = AgentTaskState.create(
        run_id=state.run_id or state.request_id,
        description=state.user_message,
        max_iterations=state.max_iterations,
        requirements=requirements,
        obligations=list(goal.obligations) if goal is not None else [],
        compound=compound,
    )
    # Preserve conversation-state keys from pre-hydrated checkpoints while
    # making the task ledger authoritative for its own namespace.
    raw.update(typed.to_payload())
    state.task_state = raw


###############################################################################
def ensure_task_state(state: AgentRunState, max_iterations: int) -> None:
    """Ensure every run has a deterministic root task in its state."""

    raw = dict(state.task_state)
    typed = AgentTaskState.from_payload(
        raw,
        run_id=state.run_id or state.request_id,
        description=state.user_message,
        max_iterations=max_iterations,
    )
    typed = typed.model_copy(
        update={
            "current_iteration": max(0, state.current_iteration),
            "max_iterations": max(1, int(max_iterations)),
        }
    )
    raw.update(typed.to_payload())
    state.task_state = raw


###############################################################################
def completion_checks(state: AgentRunState) -> dict[str, bool]:
    evidence_checks = CompletionEvaluator.data_checks(state)
    completed_data = evidence_checks["required_data_retrieved"]
    discovery_results = [
        result for result in state.tool_results if result.tool_name in DISCOVERY_TOOLS
    ]
    catalog_discovery_only = (
        state.goal is not None
        and state.goal.operation == "discover_available_map_data"
        and state.goal.presentation == "text"
    )
    if catalog_discovery_only:
        latest_discovery = discovery_results[-1] if discovery_results else None
        latest_data = (
            latest_discovery.data
            if latest_discovery is not None and isinstance(latest_discovery.data, dict)
            else None
        )
        capabilities_discovered = bool(
            latest_discovery is not None
            and latest_discovery.status in {"success", "valid_empty"}
            and latest_data is not None
            and "next_cursor" in latest_data
            and latest_data.get("next_cursor") is None
        )
    else:
        capabilities_discovered = any(
            result.status in {"success", "valid_empty"} for result in discovery_results
        )
    geocode_location_resolved = (
        is_text_location_lookup(state.route)
        and bool(state.location_refs)
        and any(
            result.tool_name == "resolve_geospatial_location"
            and result.status == "success"
            for result in state.tool_results
        )
    )
    evidence_inspected = any(
        result.tool_name == "inspect_evidence"
        and result.status in {"success", "valid_empty"}
        for result in state.tool_results
    )
    data_completed = completed_data or geocode_location_resolved
    # Without required evidence there is no provider request a scope could
    # be applied to; the map candidate's own layers carry the scope check.
    map_scope_applied = not (
        state.completion_contract and state.completion_contract.evidence_required
    ) and (
        state.prepared_map_session is not None
        or (state.active_map_session is not None and state.render_verified)
    )
    return {
        "location_resolved": route_target_location_available(state),
        "search_area_bound": route_target_location_available(state),
        "result_locations_derived": analysis_complete(state),
        "measurement_computed": any(
            result.tool_name == "measure_geospatial" and result.status == "success"
            for result in state.tool_results
        ),
        "required_data_retrieved": data_completed,
        "evidence_inspected": evidence_inspected,
        "capabilities_discovered": capabilities_discovered,
        "temporal_scope_applied": evidence_checks["temporal_scope_applied"]
        or map_scope_applied,
        # A successful map-plan observation is the server-owned proof
        # that the requested spatial scope was applied.  Location-only
        # map requests have no data tool result, so using ``completed_data``
        # alone left their spatial task pending even after a valid
        # candidate had been prepared.
        "spatial_scope_applied": evidence_checks["spatial_scope_applied"]
        or geocode_location_resolved
        or map_scope_applied,
        "map_candidate_prepared": state.prepared_map_session is not None
        or (state.active_map_session is not None and state.render_verified),
        "render_verified": bool(state.render_verified),
        "requested_transform_applied": not requested_transform_unmet(state),
        "locations_marked": not unmarked_route_targets(state),
    }


###############################################################################
def pending_native_requirements(
    state: AgentRunState, *, include_render: bool = True
) -> list[str]:
    contract = state.completion_contract
    if contract is None:
        return []
    # Scope is bound by the server-owned execution adapter.  A
    # successful/empty/partial capability observation therefore proves
    # that the selected temporal and spatial contract was applied to the
    # provider request, without trusting model-supplied geometry.
    checks = completion_checks(state)
    required = list(contract.requirements)
    if contract.temporal_scope_required:
        required.append("temporal_scope_applied")
    if contract.spatial_scope_required:
        required.append("spatial_scope_applied")
    if requested_transform_unmet(state):
        required.append("requested_transform_applied")
    if (
        include_render
        and contract.render_verification_required
        and state.render_observations
    ):
        # Before the first candidate is prepared, map_candidate_prepared
        # is the actionable obligation. Once the browser has reported a
        # result, expose the explicit render requirement so a failed
        # observation drives a correction rather than a false completion.
        required.append("render_verified")
    return [name for name in dict.fromkeys(required) if not checks.get(name, False)]


###############################################################################
def tools_closing_requirements(pending: list[str], tool_names: list[str]) -> list[str]:
    """Exposed tools whose results can move a pending requirement.

    A requirement outside the table is treated as closable by any tool,
    so an unknown obligation never ends a run early.
    """

    closing: set[str] = set()
    for requirement in pending:
        tools = REQUIREMENT_TOOLS.get(requirement)
        if tools is None:
            return list(tool_names)
        closing |= tools
    return [name for name in tool_names if name in closing]


###############################################################################
def pending_catalog_discovery_cursor(state: AgentRunState) -> str | None:
    """Return the next catalog page cursor for a discovery-only route."""

    if state.goal is None or state.goal.operation != "discover_available_map_data":
        return None
    latest = next(
        (
            result
            for result in reversed(state.tool_results)
            if result.tool_name in DISCOVERY_TOOLS
        ),
        None,
    )
    if (
        latest is None
        or latest.tool_name != "discover_geospatial_capabilities"
        or latest.status != "success"
        or not isinstance(latest.data, dict)
    ):
        return None
    cursor = latest.data.get("next_cursor")
    return str(cursor).strip() if cursor is not None and str(cursor).strip() else None


###############################################################################
def sync_task_state(state: AgentRunState) -> None:
    """Derive task statuses solely from completion obligations/results."""

    raw = dict(state.task_state)
    typed = AgentTaskState.from_payload(
        raw,
        run_id=state.run_id or state.request_id,
        description=state.user_message,
        max_iterations=state.max_iterations,
    )
    checks = completion_checks(state)
    names = list(state.completion_requirements)
    requirements: list[CompletionRequirement] = []
    requirement_kinds: dict[str, CompletionRequirementKind] = {
        "location_resolved": "location",
        "search_area_bound": "location",
        "result_locations_derived": "evidence_analysis",
        "measurement_computed": "evidence_analysis",
        "capabilities_discovered": "capability_discovery",
        "required_data_retrieved": "provider_data",
        "evidence_inspected": "evidence_inspection",
        "temporal_scope_applied": "temporal_scope",
        "spatial_scope_applied": "spatial_scope",
        "map_candidate_prepared": "map_candidate",
        "locations_marked": "map_candidate",
        "render_verified": "render_ack",
    }
    existing = {item.name: item for item in typed.completion_requirements}
    for name in names:
        prior = existing.get(name)
        status: CompletionStatus
        if checks.get(name, False):
            status = "satisfied"
            failure_code = None
        else:
            status = prior.status if prior is not None else "pending"
            failure_code = prior.failure_code if prior is not None else None
            if status == "satisfied":
                status = "pending"
        requirements.append(
            CompletionRequirement(
                name=name,
                kind=requirement_kinds.get(name),
                required=True,
                status=status,
                target_id=prior.target_id if prior is not None else None,
                evidence_ref=prior.evidence_ref if prior is not None else None,
                failure_code=failure_code,
            )
        )

    pending_names = [item.name for item in requirements if item.status == "pending"]
    pending = set(pending_names)
    failed = {item.name for item in requirements if item.status == "failed"}
    completed_targets = set(state.location_refs)
    for result in state.tool_results:
        if result.status not in {"success", "valid_empty", "partial"}:
            continue
        if isinstance(result.data, dict):
            target = result.data.get("target_id") or result.data.get("targetId")
            if target is not None and str(target).strip():
                completed_targets.add(str(target).strip())
    updated_tasks: list[AgentTask] = []
    first_pending = pending_names[0] if pending_names else None
    target_pending = next(
        (
            task.target_id
            for task in typed.tasks
            if task.target_id and task.target_id not in completed_targets
        ),
        None,
    )
    for task in typed.tasks:
        update: dict[str, Any] = {}
        if task.task_id == typed.root_task_id:
            if failed:
                update["status"] = "failed"
            elif not pending and requirements:
                update["status"] = "completed"
            else:
                update["status"] = "in_progress"
        elif task.requirement_name:
            if task.requirement_name not in names:
                update["status"] = "blocked"
            elif task.requirement_name in failed:
                update["status"] = "failed"
            elif task.requirement_name not in pending:
                update["status"] = "completed"
            elif task.requirement_name == first_pending:
                update["status"] = "in_progress"
            else:
                update["status"] = "pending"
        elif task.target_id:
            if task.target_id in completed_targets:
                update["status"] = "completed"
            elif task.target_id == target_pending:
                update["status"] = "in_progress"
            else:
                update["status"] = "pending"
        updated_tasks.append(task.model_copy(update=update))
    active = next(
        (
            task.task_id
            for task in updated_tasks
            if task.status == "in_progress" and task.task_id != typed.root_task_id
        ),
        typed.root_task_id,
    )
    ledger_status: TaskStatus = (
        "failed"
        if failed
        else "completed"
        if requirements and not pending
        else "in_progress"
    )
    typed = typed.model_copy(
        update={
            "active_task_id": active,
            "status": ledger_status,
            "current_iteration": max(0, state.current_iteration),
            "max_iterations": state.max_iterations,
            "tasks": updated_tasks,
            "completion_requirements": requirements,
        }
    )
    raw.update(typed.to_payload())
    state.task_state = raw


###############################################################################
def set_terminal_task_state(state: AgentRunState, reason: str) -> None:
    raw = dict(state.task_state)
    typed = AgentTaskState.from_payload(
        raw,
        run_id=state.run_id or state.request_id,
        description=state.user_message,
        max_iterations=state.max_iterations,
    )
    status: TaskStatus = (
        "completed"
        if reason == "goal_satisfied"
        else "cancelled"
        if reason == "cancelled"
        else "superseded"
        if reason == "superseded"
        else "in_progress"
        if reason == "awaiting_render"
        else "blocked"
        if reason
        in {
            "iteration_budget_exhausted",
            "model_budget_exhausted",
            "tool_budget_exhausted",
            "transition_budget_exhausted",
            "run_deadline_exhausted",
            "no_progress",
            "render_recovery_exhausted",
            "clarification_required",
        }
        else "failed"
    )
    tasks = [
        task.model_copy(
            update={
                "status": (
                    status
                    if task.task_id == typed.root_task_id
                    else task.status
                    if status == "in_progress"
                    else status
                )
            }
        )
        for task in typed.tasks
    ]
    typed = typed.model_copy(update={"status": status, "tasks": tasks})
    raw.update(typed.to_payload())
    state.task_state = raw


###############################################################################
def active_task_id(state: AgentRunState) -> str | None:
    raw = state.task_state
    for key in ("active_task_id", "current_task_id", "root_task_id"):
        value = raw.get(key)
        if value is not None and str(value).strip():
            return str(value)
    return None


###############################################################################
def completion_summary(state: AgentRunState) -> CompletionSummary:
    return build_completion_summary(state, completion_checks(state))

"""Calls the server decides itself when the next action is already determined."""

from __future__ import annotations

from collections.abc import Collection
from difflib import SequenceMatcher
from typing import Any

from server.common.identifiers import (
    location_ref_matches,
    normalize_target_key,
    parse_coordinate_pair,
)
from server.common.typing import json_array, json_object
from server.domain.agent.capability_domains import CapabilityDomain
from server.domain.agent.capability_route import AgentRunState, CapabilityRoute
from server.domain.agent.map_plan import is_mark_locations_operation
from server.domain.agent.tool_result import ToolResult
from server.domain.llm.types import LLMToolCall
from server.services.agent.completion import (
    CompletionEvaluator,
    geometry_result,
    lost_data_obligations,
    lost_route_targets,
    uncovered_data_obligations,
    uncovered_route_targets,
)
from server.services.agent.policy_engine import PolicyEngine
from server.services.agent.run_obligations import pending_native_requirements
from server.services.agent.tool_registry import (
    is_active_map_update,
    unresolved_route_targets,
)


###############################################################################
def _queried_location_ref(result: ToolResult) -> str:
    query = json_object(json_object(result.data).get("query"))
    return str(query.get("location_ref") or "")


###############################################################################
def location_only_map_calls(
    state: AgentRunState, route: CapabilityRoute
) -> list[LLMToolCall]:
    """Complete a location-only map when the model stops after resolving it.

    Some providers can return a polished final answer after a successful
    location lookup without issuing the required map-plan call.  Keep the
    completion contract server-owned for this narrow route: reuse the
    validated location and the normal typed tool boundary, without
    fabricating a layer or changing the configured provider/model.
    """

    if not needs_location_only_map_recovery(state, route):
        return []
    mark_refs = mark_recovery_refs(state, route)
    location_ref = None if mark_refs else location_only_map_recovery_ref(state, route)
    if not mark_refs and location_ref is None:
        return []
    actions: list[dict[str, Any]] = (
        [{"action": "mark_locations", "location_refs": mark_refs}]
        if mark_refs
        else [
            {
                "action": "set_viewport",
                "strategy": "fit_location",
                "location_ref": str(location_ref),
                **(
                    {"target_area_km2": route.target_area_km2}
                    if route.target_area_km2
                    else {}
                ),
            }
        ]
    )
    return [
        LLMToolCall(
            id=f"server-location-map-recovery-{state.request_id}",
            name="apply_map_plan",
            arguments={"actions": actions},
        )
    ]


###############################################################################
def route_target_calls(
    state: AgentRunState, available_tools: Collection[str]
) -> list[LLMToolCall]:
    """Look up the route's places when the route already fixes every lookup.

    A place's type decides how its candidates are ranked, so the model takes
    the step when one is missing. Coordinates need no type, and neither does a
    route whose correction already brought text instead of the lookup.
    """

    name = "resolve_geospatial_location"
    route = state.route
    if (
        route is None
        or name not in available_tools
        or is_active_map_update(route, state)
    ):
        return []
    types = {
        normalize_target_key(target): kind
        for target, kind in route.target_types.items()
    }
    untyped_allowed = (
        state.route_source == "fast"
        and route.operation == "show_location_on_map"
        and route.presentation == "both"
    ) or (state.no_progress_corrections > 0 and route.presentation != "text")
    calls: list[LLMToolCall] = []
    for index, target in enumerate(unresolved_route_targets(state)):
        kind = types.get(normalize_target_key(target))
        if (
            kind is None
            and not untyped_allowed
            and parse_coordinate_pair(target) is None
        ):
            return []
        calls.append(
            LLMToolCall(
                id=f"server-target-resolution-{state.current_iteration}-{index}",
                name=name,
                arguments={
                    "query": target,
                    **({"expected_location_type": kind} if kind else {}),
                },
            )
        )
    return calls


###############################################################################
def empty_result_alternative_calls(
    state: AgentRunState,
    route: CapabilityRoute,
    step_results: list[ToolResult],
    policy_engine: PolicyEngine | None,
) -> list[LLMToolCall]:
    """Query one same-kind source for each place a source found nothing at.

    One catalog's empty result (USGS outside the US, say) is not yet the
    answer: a source of the same phenomenon and data kind that covers the
    place is queried once, through the normal typed tool boundary.  A
    source the user named keeps its empty result as the answer.
    """

    name = "execute_geospatial_capability"
    if policy_engine is None or route.explicit_capability_ids:
        return []

    executed = {
        (result.metadata.capability_id, _queried_location_ref(result).casefold())
        for result in [*state.tool_results, *step_results]
        if result.tool_name == name
    }
    calls: list[LLMToolCall] = []
    for result in step_results:
        capability_id = result.metadata.capability_id
        if (
            result.tool_name != name
            or result.status != "valid_empty"
            or not capability_id
        ):
            continue
        location_ref = _queried_location_ref(result)
        location = next(
            (
                item
                for key, item in state.location_refs.items()
                if location_ref
                and location_ref_matches(location_ref, str(key), item.label)
            ),
            None,
        )
        key = f"{capability_id}|{location_ref.casefold()}"
        if location is None or key in state.empty_result_alternatives:
            continue
        state.empty_result_alternatives = [*state.empty_result_alternatives, key][-32:]
        alternative = policy_engine.substitute_for(capability_id, location, state)
        alternative_id = str(json_object(alternative).get("id") or "")
        target = (alternative_id, location_ref.casefold())
        if not alternative_id or target in executed or (alternative_id, "") in executed:
            continue
        executed.add(target)
        state.capability_ids = list(
            dict.fromkeys([*state.capability_ids, alternative_id])
        )
        calls.append(
            LLMToolCall(
                id=f"server-empty-alternative-{state.request_id}-{len(state.empty_result_alternatives)}",
                name=name,
                arguments={
                    "capability_id": alternative_id,
                    "location_ref": location_ref,
                },
            )
        )
    return calls


###############################################################################
def evidence_map_calls(
    state: AgentRunState,
    route: CapabilityRoute,
    *,
    stalled: bool = False,
) -> list[LLMToolCall]:
    """Map retrieved evidence when the model stalls with only the map left.

    Weaker models re-call a finished retrieval or run out of calls after
    the data is complete.  The next action is then unambiguous: show the
    run's evidence.  It runs once per run through the normal typed map
    boundary, so every map-plan validation still applies.

    A ``stalled`` run is ending with nothing further retrievable: every
    still-missing place and dataset is settled as lost.  When that loses
    requested data, no derived result can be computed from it either, so
    the retrieved evidence itself is mapped.  The answer still reports
    every unmet requirement.
    """

    if (
        state.evidence_map_recovered
        or route.task_mode != "execute"
        or route.presentation not in {"map", "both"}
        or state.prepared_map_session is not None
    ):
        return []
    if stalled:
        # The run retrieves nothing more: whatever is missing is lost.
        state.lost_data_obligations = uncovered_data_obligations(state)
        state.unavailable_targets = list(
            dict.fromkeys([*state.unavailable_targets, *uncovered_route_targets(state)])
        )
    inputs_lost = stalled and bool(
        lost_data_obligations(state) or lost_route_targets(state)
    )
    pending = set(pending_native_requirements(state))
    if CompletionEvaluator.data_checks(state)["retrievable_data_retrieved"]:
        # Nothing can still supply the missing data: map what was retrieved.
        pending.discard("required_data_retrieved")
    if inputs_lost:
        # A result derived from lost data cannot exist: show what was retrieved.
        pending -= {"result_locations_derived", "measurement_computed"}
    if not pending or not pending <= {"map_candidate_prepared", "render_verified"}:
        return []
    layers = recoverable_evidence_layers(state, route) or (
        recoverable_evidence_layers(state, route, raw=True) if inputs_lost else []
    )
    if not layers:
        return []
    state.evidence_map_recovered = True
    return [
        LLMToolCall(
            id=f"server-evidence-map-recovery-{state.request_id}",
            name="apply_map_plan",
            arguments={
                "actions": [
                    *(
                        {
                            "action": "add_evidence_layer",
                            "evidence_ref": evidence_ref,
                            "capability_id": capability_id,
                        }
                        for evidence_ref, capability_id in layers
                    ),
                    {
                        "action": "set_viewport",
                        "strategy": "fit_evidence",
                        "evidence_refs": [evidence_ref for evidence_ref, _ in layers],
                    },
                ],
            },
        )
    ]


###############################################################################
def recoverable_evidence_layers(
    state: AgentRunState, route: CapabilityRoute, *, raw: bool = False
) -> list[tuple[str, str]]:
    """Evidence the run itself produced that a map should show.

    ``raw`` selects the retrieved layers even where the route asks for a
    derived result.
    """

    if route.requires_geometry and not raw:
        # The derived geometry the map must show (regions clipped to
        # buffers), not the raw inputs it was computed from.
        geometry = geometry_result(state)
        if (
            geometry is None
            or geometry.status != "success"
            or not geometry.evidence_refs
        ):
            return []
        # A clip of regions by quake buffers has two sources; the layer
        # takes its first input's (the regions it reshapes).
        capability_id = geometry.metadata.capability_id or next(
            (
                str(item)
                for item in json_array(
                    json_object(geometry.data).get("parent_capability_ids")
                )
                if item
            ),
            None,
        )
        return [(geometry.evidence_refs[0], capability_id)] if capability_id else []
    if route.analysis is not None and not raw:
        # A ranking is shown through its derived, located result set.
        derived = next(
            (
                result
                for result in reversed(state.tool_results)
                if result.tool_name == "transform_evidence"
                and result.status == "success"
                and result.metadata.capability_id
                and result.evidence_refs
                and int(json_object(result.data).get("located_record_count") or 0) > 0
            ),
            None,
        )
        return (
            [(derived.evidence_refs[0], str(derived.metadata.capability_id))]
            if derived is not None
            else []
        )
    layers: list[tuple[str, str]] = []
    for result in state.tool_results:
        if (
            result.tool_name == "execute_geospatial_capability"
            and result.status in {"success", "partial"}
            and result.metadata.capability_id
            and result.metadata.result_type in {"features", "raster"}
        ):
            layers.extend(
                (evidence_ref, str(result.metadata.capability_id))
                for evidence_ref in result.evidence_refs
            )
    return list(dict.fromkeys(layers))[:8]


###############################################################################
def location_only_map_recovery_ref(
    state: AgentRunState,
    route: CapabilityRoute | None = None,
) -> str | None:
    attempts = [
        result
        for result in state.tool_results
        if result.tool_name == "resolve_geospatial_location"
    ]
    location_results = [result for result in attempts if result.status == "success"]
    if len(location_results) < len(attempts) or (
        state.route is not None and unresolved_route_targets(state)
    ):
        # A lookup this turn failed or was ambiguous, or a requested place
        # is still unresolved: a location hydrated from an earlier turn
        # (a parent such as "Berlin") must not stand in for it.
        return None
    target_ids = [
        str(result.data.get("target_id") or "").strip()
        for result in location_results
        if isinstance(result.data, dict)
        and str(result.data.get("target_id") or "").strip()
    ]
    normalized_target_ids = {
        " ".join(target_id.casefold().split()) for target_id in target_ids
    }
    if (
        target_ids
        and len(target_ids) == len(location_results)
        and len(normalized_target_ids) == 1
    ):
        target_id = target_ids[0]
        if target_id in state.location_refs:
            return target_id
        normalized_target_id = target_id.casefold()
        for location_ref in state.location_refs:
            if location_ref.casefold() == normalized_target_id:
                return location_ref
        return None
    if route is not None and len(route.target_refs) > 1:
        # One viewport fit cannot present several named targets; leave
        # the obligation to the model instead of claiming them covered.
        return None
    if not location_results and len(state.location_refs) == 1:
        return next(iter(state.location_refs))
    if not location_results and route is not None and len(route.target_refs) == 1:
        target_ref = " ".join(route.target_refs[0].casefold().split())
        close_matches = [
            location_ref
            for location_ref in state.location_refs
            if SequenceMatcher(
                None,
                " ".join(location_ref.casefold().split()),
                target_ref,
            ).ratio()
            >= 0.9
        ]
        if len(close_matches) == 1:
            return close_matches[0]
    return None


###############################################################################
def mark_recovery_refs(
    state: AgentRunState,
    route: CapabilityRoute,
) -> list[str]:
    """Location refs of every place a marking route names, once all resolved."""

    if not is_mark_locations_operation(route.operation) or unresolved_route_targets(
        state
    ):
        return []
    refs: list[str] = []
    for target in route.target_refs:
        # The target's own lookup first: another lookup can return a
        # building whose label also names this place.
        ref = next(
            (
                key
                for key in state.location_refs
                if location_ref_matches(str(target), str(key), None)
            ),
            None,
        ) or next(
            (
                key
                for key, location in state.location_refs.items()
                if location_ref_matches(str(target), str(key), location.label)
            ),
            None,
        )
        if ref is None:
            return []
        refs.append(ref)
    return list(dict.fromkeys(refs))


###############################################################################
def needs_location_only_map_recovery(
    state: AgentRunState,
    route: CapabilityRoute,
) -> bool:
    if (
        route.task_mode != "execute"
        or route.primary_domain is not CapabilityDomain.MAP_RENDERING
        or route.presentation not in {"map", "both"}
        or route.secondary_domains
        or state.prepared_map_session is not None
    ):
        return False
    contract = state.completion_contract
    if contract is None or not contract.map_preparation_required:
        return False
    if contract.evidence_required:
        return False
    # The contract, not a vocabulary allow-list, determines whether this
    # is a location-only presentation.  Capability choice remains the
    # model's responsibility for hydrated native runs.
    if is_mark_locations_operation(route.operation):
        return bool(mark_recovery_refs(state, route))
    return location_only_map_recovery_ref(state, route) is not None

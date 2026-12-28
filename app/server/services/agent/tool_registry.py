"""Single source of truth for tools exposed by the native agent harness."""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any

from server.common.identifiers import location_ref_matches
from server.domain.agent.capability_domains import CapabilityDomain
from server.domain.agent.tools import RegisteredTool
from server.services.agent.basemap_intent import names_centre, refers_to_layer
from server.services.agent.completion import (
    analysis_unsupported,
    geometry_result,
    ranks_covered_targets,
    requested_transform_unmet,
    uncovered_data_obligations,
    uncovered_route_targets,
)
from server.services.agent.policy_engine import (
    is_text_location_lookup,
    route_allows_capability_execution,
    route_offers_capability_execution,
)
from server.services.agent.route_references import place_targets, route_reference_kind
from server.services.geospatial.runtime_registry import RuntimeRegistry
from server.domain.llm.types import LLMToolCall, LLMToolDefinition

if TYPE_CHECKING:
    from server.domain.agent.capability_route import (
        AgentPhase,
        AgentRunState,
        CapabilityRoute,
    )
    from server.contracts.geospatial import MapSession


###############################################################################
class ToolRegistry:
    """Register, expose, and retrieve the typed native tool catalogue.

    Capability manifests are data, while this registry contains only the small
    permanent meta-tool surface. Capability-specific eligibility is applied by
    the route compiler and the registered semantic validators at execution
    time; there is no second registry.
    """

    # -------------------------------------------------------------------------
    def __init__(self, *, runtime_registry: RuntimeRegistry | None = None) -> None:
        # Retain the shared runtime reference for diagnostics and composition
        # checks. Tool eligibility is intentionally not inferred from it here.
        self.runtime_registry = runtime_registry
        self._registered_tools: dict[str, RegisteredTool] = {}

    # -------------------------------------------------------------------------
    def register(self, tool: RegisteredTool) -> None:
        """Register one typed tool and reject duplicate definitions."""

        name = tool.definition.name.strip()
        if not name:
            raise ValueError("Registered tools must have a non-empty name.")
        if name != tool.definition.name:
            raise ValueError(
                "Registered tool names must not contain surrounding whitespace."
            )
        if name in self._registered_tools:
            raise ValueError(f"Tool '{name}' is already registered.")
        self._registered_tools[name] = tool

    # -------------------------------------------------------------------------
    def get(self, name: str) -> RegisteredTool | None:
        """Return one registered tool by its exact public name."""

        return self._registered_tools.get(str(name).strip())

    # -------------------------------------------------------------------------
    def result_cacheable(self, tool_name: str) -> bool:
        registered = self.get(tool_name)
        return registered is not None and registered.idempotent

    # -------------------------------------------------------------------------
    def fingerprint(self, call: LLMToolCall) -> str:
        """Identify a call by its tool and normalized arguments."""

        arguments = call.arguments
        registered = self.get(call.name)
        if registered is not None and isinstance(arguments, dict):
            try:
                arguments = registered.input_model.model_validate(arguments).model_dump(
                    mode="json", exclude_none=True, exclude_defaults=True
                )
            except Exception:
                # JSON object ordering is canonicalized by the serializer
                # below; retain malformed arguments for the typed executor.
                pass
        payload = {
            "name": call.name,
            "arguments": arguments,
            "parse_error": call.parse_error,
        }
        encoded = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), default=str
        )
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    # -------------------------------------------------------------------------
    def expose(
        self, state: "AgentRunState", *, phase: "AgentPhase | None" = None
    ) -> list[LLMToolDefinition]:
        """Return only tools valid for the current native run state.

        ``phase`` previews the exposure of another phase without recording it.
        """

        current_phase = phase or state.phase
        exposed: list[LLMToolDefinition] = []
        active_map_update = _is_active_map_update(state)
        source_parameters = self._source_parameters(state)
        for registered in self._registered_tools.values():
            if (
                registered.visibility == "internal"
                and current_phase.value != "route_request"
            ):
                continue
            if current_phase not in registered.phases:
                continue
            if not _task_mode_allows_tool(registered, state):
                continue
            if not _domain_allows_tool(registered, state):
                continue
            if active_map_update and registered.definition.name in {
                "discover_geospatial_capabilities",
                "discover_geospatial_provider_layers",
                "describe_geospatial_capability",
                "inspect_evidence",
                "transform_evidence",
            }:
                continue
            if not self._prerequisites_satisfied(registered.prerequisites, state):
                continue
            definition = registered.definition
            if (
                definition.name == "describe_geospatial_capability"
                and source_parameters is not None
                and route_allows_capability_execution(state.route)
            ):
                # The execute tool already states every source's contract;
                # offering this too only invites a step that adds nothing.
                continue
            if (
                definition.name == "execute_geospatial_capability"
                and state.capability_ids
            ):
                schema = dict(definition.parameters_json_schema)
                properties = dict(schema.get("properties") or {})
                if source_parameters is not None:
                    properties.update(source_parameters)
                else:
                    properties["arguments"] = {
                        **dict(properties.get("arguments") or {}),
                        "description": "Capability-specific arguments. Call describe_geospatial_capability for the selected capability's argument_schema before execution; contracts differ between capabilities.",
                    }
                properties["capability_id"] = {
                    **dict(properties.get("capability_id") or {}),
                    "enum": list(state.capability_ids),
                }
                schema["properties"] = properties
                definition = LLMToolDefinition(
                    name=definition.name,
                    description=definition.description,
                    parameters_json_schema=schema,
                )
            exposed.append(definition)
            if phase is None and len(state.exposure_trace) < 64:
                state.exposure_trace.append(
                    {
                        "iteration": state.current_iteration,
                        "phase": state.phase.value,
                        "tool": definition.name,
                        "reason": "task_mode_domain_phase_and_prerequisites_satisfied",
                    }
                )
        return exposed

    # -------------------------------------------------------------------------
    def _source_parameters(
        self, state: "AgentRunState"
    ) -> dict[str, dict[str, Any]] | None:
        """The execute parameters that spell out every shortlisted source."""

        execute = self._registered_tools.get("execute_geospatial_capability")
        if execute is None or execute.parameters_provider is None:
            return None
        return execute.parameters_provider(state)

    # -------------------------------------------------------------------------
    @staticmethod
    def _prerequisites_satisfied(
        prerequisites: frozenset[str], state: "AgentRunState"
    ) -> bool:
        has_location = route_target_location_available(state)
        for prerequisite in prerequisites:
            if prerequisite == "route" and state.route is None:
                return False
            if prerequisite == "capability_shortlist" and not state.capability_ids:
                return False
            if (
                prerequisite == "capability_shortlist_missing"
                and state.capability_ids
                and not _catalog_discovery_can_continue(state)
                and not follow_up_investigation_open(state)
            ):
                return False
            if prerequisite == "location" and not has_location:
                return False
            if prerequisite == "location_required" and (
                state.route is None
                or (
                    state.route.location_mode == "none"
                    and not _names_unresolved_place(state)
                )
            ):
                return False
            if (
                prerequisite == "location_missing"
                and has_location
                and not follow_up_investigation_open(state)
            ):
                return False
            if prerequisite == "location_if_required" and (
                state.route is not None
                and state.route.location_mode != "none"
                and not has_location
            ):
                return False
            if (
                prerequisite == "analysis_complete_if_required"
                and not analysis_complete(state)
            ):
                return False
            if prerequisite == "evidence" and not _evidence_available_for_route(state):
                return False
            if (
                prerequisite == "evidence_analysis_required"
                and not _evidence_analysis_required(state)
            ):
                return False
            if (
                prerequisite == "history_recall_required"
                and not _history_recall_required(state)
            ):
                return False
            if prerequisite == "data_obligation_unmet" and not _data_obligation_unmet(
                state
            ):
                return False
            if prerequisite == "active_map" and state.active_map_session is None:
                return False
            if prerequisite == "measurement_relevant" and not _measurement_relevant(
                state
            ):
                return False
            if prerequisite == "provider_discovery_route":
                if state.route is None:
                    return False
                route_domains = {
                    state.route.primary_domain,
                    *state.route.secondary_domains,
                }
                if CapabilityDomain.PROVIDER_DISCOVERY not in route_domains:
                    return False
            if prerequisite == "data_route":
                if state.route is None:
                    return False
                if (
                    state.route.operation == "discover_available_map_data"
                    and state.route.presentation == "text"
                ):
                    return False
                route_domains = {
                    state.route.primary_domain,
                    *state.route.secondary_domains,
                }
                if state.route.primary_domain is CapabilityDomain.MAP_STATE or (
                    state.route.primary_domain is CapabilityDomain.MAP_RENDERING
                    and CapabilityDomain.DATA_RETRIEVAL not in route_domains
                ):
                    return False
            if prerequisite == "map_presentation":
                if state.route is None or state.route.presentation not in {
                    "map",
                    "both",
                }:
                    return False
        return True


###############################################################################
def _catalog_discovery_can_continue(state: "AgentRunState") -> bool:
    """Expose discovery again only while a catalog page remains or a retry is needed."""

    route = state.route
    if route is None or route.operation != "discover_available_map_data":
        return False
    discovery_results = [
        result
        for result in state.tool_results
        if result.tool_name == "discover_geospatial_capabilities"
    ]
    if not discovery_results:
        return True
    latest = discovery_results[-1]
    if latest.status not in {"success", "valid_empty"}:
        return True
    return bool(
        isinstance(latest.data, dict)
        and latest.data.get("next_cursor") not in {None, ""}
    )


_ACTIVE_MAP_UPDATE_OPERATIONS = frozenset(
    {
        "remove_layer",
        "set_layer_visibility",
        "set_layer_opacity",
        "set_basemap",
        "change_basemap",
        "keep_only_layers",
        "fit_layer",
        "reset_view",
        "zoom_in",
        "zoom_out",
        "pan",
        "recenter",
    }
)
# Active-map operations whose targets are layers or styles, never places.
_LAYER_OPERATIONS = _ACTIVE_MAP_UPDATE_OPERATIONS - {
    "zoom_in",
    "zoom_out",
    "pan",
    "recenter",
}


###############################################################################
def route_target_location_available(state: "AgentRunState") -> bool:
    """Check the validated route targets, not merely any prior map state."""

    route = state.route
    if _is_active_map_update(state):
        return state.active_map_session is not None and not _names_unresolved_place(
            state
        )
    target_refs = _route_location_targets(state)
    if not target_refs and route is not None and route.location_mode == "search_area":
        return False
    if not target_refs:
        return bool(state.location_refs) or state.active_map_session is not None
    return not unresolved_route_targets(state)


###############################################################################
def _route_location_targets(state: "AgentRunState") -> list[str]:
    route = state.route
    if route is None:
        return []
    if route.spatial_scope is not None and route.spatial_scope.target_refs:
        return place_targets(route.spatial_scope.target_refs, state)
    return place_targets(route.target_refs, state)


###############################################################################
def unresolved_route_targets(state: "AgentRunState") -> list[str]:
    """Route targets no resolved location answers to.

    A location carried over from an earlier turn only answers a target it
    matches by name: a parent ("Berlin") never stands in for a more specific
    place ("Brandenburg Gate") whose own resolution failed or was ambiguous.
    """

    return [
        str(target)
        for target in _route_location_targets(state)
        if not any(
            location_ref_matches(str(target), str(key), location.label)
            for key, location in state.location_refs.items()
        )
    ]


###############################################################################
def resolved_route_target_names(state: "AgentRunState") -> list[list[str]]:
    """Spellings of each resolved target of a multi-place route.

    An answer about several places must be able to name every one of them;
    each entry lists the spellings (request name, label, label head) that
    count as naming that target. Single-target routes return nothing.
    """

    targets = _route_location_targets(state)
    if len(targets) < 2:
        return []
    names: list[list[str]] = []
    for target in targets:
        location = next(
            (
                item
                for key, item in state.location_refs.items()
                if location_ref_matches(str(target), str(key), item.label)
            ),
            None,
        )
        if location is not None:
            names.append(
                list(
                    dict.fromkeys(
                        spelling
                        for spelling in (
                            str(target),
                            location.label,
                            location.label.split(",")[0].strip(),
                        )
                        if spelling
                    )
                )
            )
    return names


###############################################################################
def _is_active_map_update(state: "AgentRunState") -> bool:
    return state.route is not None and is_active_map_update(state.route, state)


###############################################################################
def is_active_map_update(route: "CapabilityRoute", state: "AgentRunState") -> bool:
    """Return whether the route mutates the already-rendered map session.

    The route operation is free text, so any verb counts when every target
    names a layer already on the map: those targets are layers, not places.
    """

    session = state.active_map_session
    if (
        route.task_mode != "execute"
        or route.primary_domain is not CapabilityDomain.MAP_STATE
        or session is None
        or route.spatial_scope is not None
    ):
        return False
    if str(route.operation or "").strip().casefold() in _ACTIVE_MAP_UPDATE_OPERATIONS:
        return True
    return all(
        _names_layer(target, session)
        for target in (str(ref).strip() for ref in route.target_refs)
        if target
    )


###############################################################################
def _names_layer(target: str, session: "MapSession") -> bool:
    folded = target.casefold()
    return any(
        folded in name.casefold() or name.casefold() in folded
        for instance in session.overlay_collection.instances
        for name in (instance.instance_id, instance.capability_id, instance.label)
        if name
    )


###############################################################################
def _names_unresolved_place(state: "AgentRunState") -> bool:
    """Whether a change to the active map ("zoom to Potsdam") names a new place.

    Viewport operations count as active-map updates, which would otherwise
    treat the shown place as the target and hide the location resolver.
    """

    route = state.route
    session = state.active_map_session
    if (
        route is None
        or route.primary_domain is not CapabilityDomain.MAP_STATE
        or session is None
        or str(route.operation or "").strip().casefold() in _LAYER_OPERATIONS
    ):
        return False
    for target in (str(ref).strip() for ref in route.target_refs):
        if (
            not target
            or names_centre(target)
            or refers_to_layer(target)
            or _names_layer(target, session)
            or route_reference_kind(target, state) != "location"
            or any(
                location_ref_matches(target, str(key), location.label)
                for key, location in state.location_refs.items()
            )
            or location_ref_matches(
                target, session.resolved_location.label, session.resolved_location.label
            )
        ):
            continue
        return True
    return False


###############################################################################
def _evidence_available_for_route(state: "AgentRunState") -> bool:
    """Do not expose stale evidence tools before a new map-data retrieval."""

    route = state.route
    if (
        route is not None
        and route.requires_geometry
        and not route.capability_queries
        and state.location_refs
    ):
        # A geometry derived from resolved places alone (a buffer around a
        # place) needs no retrieved evidence before transform_evidence.
        return True
    route_domains: set[CapabilityDomain] = (
        {
            route.primary_domain,
            *route.secondary_domains,
        }
        if route is not None
        else set()
    )
    if (
        route is not None
        and CapabilityDomain.DATA_RETRIEVAL in route_domains
        and route.presentation in {"map", "both"}
        and str(route.operation or "").strip().casefold()
        in {"", "retrieve", "search", "query", "add_layer"}
    ):
        return any(
            result.status in {"success", "valid_empty", "partial"}
            and bool(result.evidence_refs)
            for result in state.tool_results
        )
    return bool(state.evidence_refs)


###############################################################################
def _task_mode_allows_tool(registered: RegisteredTool, state: "AgentRunState") -> bool:
    """Keep execution tools out of answer/clarify model turns."""

    if registered.visibility == "internal":
        return True
    if state.route is None and state.phase.value == "route_request":
        return True
    return state.route is not None and state.route.task_mode == "execute"


###############################################################################
def _route_domains(state: "AgentRunState") -> set[CapabilityDomain]:
    route = state.route
    if route is None:
        return set()
    return {route.primary_domain, *route.secondary_domains}


###############################################################################
def _domain_allows_tool(registered: RegisteredTool, state: "AgentRunState") -> bool:
    """Expose only tools that can satisfy the validated route's domains."""

    if registered.visibility == "internal" or state.route is None:
        return True
    route = state.route
    route_domains = _route_domains(state)
    if registered.definition.name == "resolve_geospatial_location":
        return (route.location_mode != "none" or _names_unresolved_place(state)) and (
            not route_target_location_available(state)
            or follow_up_investigation_open(state)
        )
    if registered.definition.name == "apply_map_plan":
        # A map must not present evidence whose requested filter failed.
        return route.presentation in {"map", "both"} and not requested_transform_unmet(
            state
        )
    if (
        registered.definition.name == "execute_geospatial_capability"
        and not route_offers_capability_execution(route)
    ):
        return False
    if (
        registered.definition.name == "discover_geospatial_capabilities"
        and is_text_location_lookup(route)
    ):
        return False
    if route.primary_domain is CapabilityDomain.MAP_STATE:
        return registered.definition.name == "apply_map_plan"
    if (
        route.primary_domain is CapabilityDomain.MAP_RENDERING
        and route.presentation in {"map", "both"}
        and not (
            CapabilityDomain.DATA_RETRIEVAL in route_domains
            or CapabilityDomain.SPATIAL_ANALYSIS in route_domains
        )
    ):
        return registered.definition.name == "apply_map_plan"
    if not registered.domains:
        return True
    return bool(registered.domains.intersection(route_domains))


###############################################################################
def _evidence_analysis_required(state: "AgentRunState") -> bool:
    route = state.route
    if route is None:
        return False
    if requested_transform_unmet(state):
        # A filter the source ignored ("shallower than 30 km") is closed only
        # by transforming the records, so the tool must be offered.
        return True
    if not route.requires_geometry and analysis_unsupported(state):
        return False
    return (
        route.analysis is not None
        or route.requires_geometry
        or CapabilityDomain.SPATIAL_ANALYSIS in _route_domains(state)
        or route.operation == "inspect_evidence"
    )


###############################################################################
def _measurement_relevant(state: "AgentRunState") -> bool:
    """Offer measurement for spatial analysis or when places can be compared."""

    route = state.route
    if route is None:
        return False
    # A compiled measurement obligation must always have its tool exposed.
    return (
        "measurement_computed" in state.completion_requirements
        or CapabilityDomain.SPATIAL_ANALYSIS in _route_domains(state)
        or len(state.location_refs) >= 2
    )


###############################################################################
def _history_recall_required(state: "AgentRunState") -> bool:
    route = state.route
    if route is None:
        return False
    terms = " ".join(
        [
            str(route.operation or ""),
            *[str(value) for value in route.capability_queries],
        ]
    ).casefold()
    return CapabilityDomain.CONVERSATION in _route_domains(state) and any(
        marker in terms
        for marker in ("history", "conversation", "earlier", "previous", "remember")
    )


###############################################################################
def _data_obligation_unmet(state: "AgentRunState") -> bool:
    if state.route is not None and state.route.analysis is not None:
        if analysis_unsupported(state):
            return False
        ids = {
            result.metadata.capability_id
            for result in state.tool_results
            if result.tool_name == "execute_geospatial_capability"
            and result.status in {"success", "partial", "valid_empty"}
            and result.metadata.result_type != "raster"
            and result.metadata.capability_id
        }
        return not ids or bool(uncovered_data_obligations(state))
    contract = state.completion_contract
    if contract is not None and contract.data_requirement != "provider_data":
        return True
    if uncovered_route_targets(state) or uncovered_data_obligations(state):
        return True
    successful_data_tools = {
        "execute_geospatial_capability",
        "inspect_evidence",
        "transform_evidence",
    }
    return not any(
        (
            result.status in {"success", "partial"}
            or (
                result.status == "valid_empty"
                and result.semantic_outcome != "not_found"
            )
        )
        and result.tool_name in successful_data_tools
        for result in state.tool_results
    )


__all__ = ["ToolRegistry"]


###############################################################################
def follow_up_investigation_open(state: "AgentRunState") -> bool:
    """Whether an analysis found its result places but queries remain unserved.

    "The strongest earthquake in Europe and the weather there" first derives
    the epicentre, then needs another source at that point: resolving the
    point and discovering that source must be possible again.
    """

    route = state.route
    if (
        route is None
        or route.task_mode != "execute"
        or route.analysis is None
        or not route_allows_capability_execution(route)
        or not analysis_complete(state)
    ):
        return False
    return bool(uncovered_data_obligations(state))


###############################################################################
def analysis_complete(state: "AgentRunState") -> bool:
    route = state.route
    if route is None:
        return True
    if route.requires_geometry:
        return geometry_result(state) is not None
    if (
        route.analysis is None
        or analysis_unsupported(state)
        or ranks_covered_targets(state)
    ):
        return True
    return any(
        result.tool_name == "transform_evidence"
        and (
            result.status == "valid_empty"
            or (
                result.status == "success"
                and isinstance(result.data, dict)
                and result.data.get("located_record_count", 0) >= 1
            )
        )
        for result in state.tool_results
    )

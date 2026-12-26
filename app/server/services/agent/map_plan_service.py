"""Canonical typed map-plan application boundary."""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable
from typing import Any, Protocol, cast

from server.common.identifiers import (
    location_ref_matches,
    mentions_coordinates,
    normalize_target_key,
)
from server.common.logging_handlers import log_unexpected_failure
from server.common.typing import json_object
from server.configurations.settings import MapSettings
from server.contracts.geospatial import MapSession, OverlayInstance
from server.domain.agent.capability_route import AgentRunState
from server.domain.agent.evidence import AgentEvidenceEnvelope
from server.domain.agent.task_ledger import map_fingerprint
from server.domain.agent.map_plan import (
    AddEvidenceLayerAction,
    KeepOnlyLayersAction,
    MapAction,
    MapPlan,
    MarkLocationsAction,
    RemoveLayerAction,
    SetBasemapAction,
    SetLayerOpacityAction,
    SetLayerVisibilityAction,
    SetViewportAction,
)
from server.domain.agent.presentation_contract import AREA_LOCATION_TYPES
from server.domain.agent.tool_result import (
    ToolExecutionError,
    ToolExecutionMetadata,
    ToolResult,
)
from server.repositories.agent_evidence import AgentEvidenceRepository
from server.services.agent.basemap_intent import match_requested_basemap, names_centre
from server.services.agent.capability_execution import ToolExecutionContext
from server.services.agent.completion import (
    evidence_numbers,
    geometry_result,
    layer_edit_count,
    presentation_contract,
)
from server.services.agent.final_answer_check import value_is_supported
from server.services.agent.route_references import place_targets, spells_layer
from server.services.agent.tool_registry import (
    is_active_map_update,
    unresolved_route_targets,
)
from server.services.geospatial.capability_registry import CapabilityRegistry
from server.services.geospatial.map_session_builder import (
    MapPlanBuildError,
    MapSessionBuilder,
    location_frame_points,
    session_view_bbox,
    viewport_covering_evidence,
    viewport_covering_points,
)

LOGGER = logging.getLogger(__name__)


# Digits that name a quantity or a moment rather than state a value:
# pollutant and gas names ("PM2.5", "NO2") and clock times or dates.
_ANNOTATION_NON_VALUES = re.compile(
    r"(?<![\w.])(?:PM\s?(?:2\.5|10|1)|NO2|NOx|SO2|CO2|O3|CH4|N2O)(?![\w.])"
    r"|\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2})?Z?)?\b"
    r"|\b\d{1,2}:\d{2}(?::\d{2})?\b",
    re.IGNORECASE,
)


###############################################################################
def _ungrounded_annotation(plan: MapPlan, state: AgentRunState) -> str | None:
    """Return the first marker label whose number the run's evidence lacks."""

    numbers = evidence_numbers(state)
    for action in plan.actions:
        if not isinstance(action, MarkLocationsAction):
            continue
        for label in action.annotations.values():
            values = _ANNOTATION_NON_VALUES.sub(" ", label)
            for raw in re.findall(r"\d+(?:\.\d+)?", values):
                if not value_is_supported(raw, "", numbers):
                    return label
    return None


###############################################################################
def _addressed_to_replacements(
    actions: list[MapAction], replaced: dict[str, str]
) -> list[MapAction]:
    """Point actions that address a renamed or superseded layer at its successor."""

    return [
        action.model_copy(update={"instance_id": replaced[action.instance_id]})
        if isinstance(action, (SetLayerVisibilityAction, SetLayerOpacityAction))
        and action.instance_id in replaced
        else action
        for action in actions
    ]


###############################################################################
def _query_subject(summary: dict[str, Any]) -> tuple[str, ...] | None:
    """What a data query was about, independent of its time window and filters."""

    query = json_object(summary.get("query"))
    if not query:
        return None
    return tuple(
        json.dumps(query.get(key), sort_keys=True)
        for key in (
            "operation",
            "location_ref",
            "resolved_location",
            "bbox",
            "radius_m",
        )
    )


###############################################################################
def _is_location_only_map(state: AgentRunState) -> bool:
    route = state.route
    contract = state.completion_contract
    return not (
        route is None
        or contract is None
        or contract.evidence_required
        or route.analysis is not None
        or route.location_mode != "target"
        or route.presentation not in {"map", "both"}
        or is_active_map_update(route, state)
    )


###############################################################################
def _already_shown(state: AgentRunState, candidate: MapSession) -> bool:
    """Whether the candidate is the committed map and the user still sees it.

    The client-reported view, when present, must still contain the map's
    centre; after the user panned away the same map is rendered again.
    """

    active = state.active_map_session
    if active is None or map_fingerprint(active) != map_fingerprint(candidate):
        return False
    bounds = json_object(state.map_memory.get("current_view")).get("bounds")
    if not isinstance(bounds, list):
        return True
    edges = [
        float(value)
        for value in cast(list[object], bounds)
        if isinstance(value, (int, float))
    ]
    if len(edges) != 4:
        return True
    west, south, east, north = edges
    viewport = candidate.viewport
    return (
        west <= viewport.center_longitude <= east
        and south <= viewport.center_latitude <= north
    )


###############################################################################
def targets_outside_view(state: AgentRunState, view: list[float]) -> list[str]:
    """Requested places a location-only map view does not frame.

    Evidence maps widen their view to the data and are checked per layer; a
    location-only map has nothing else to prove a place is shown, so each
    resolved route target must lie inside the view that will be rendered.
    """

    west, south, east, north = view
    return [
        target
        for target, matches in _resolved_target_locations(state)
        if not any(
            west <= location.longitude <= east and south <= location.latitude <= north
            for location in matches
        )
    ]


###############################################################################
def _resolved_target_locations(state: AgentRunState) -> list[tuple[str, list[Any]]]:
    if not _is_location_only_map(state) or state.route is None:
        return []
    resolved: list[tuple[str, list[Any]]] = []
    for target in state.route.target_refs:
        matches = [
            location
            for key, location in state.location_refs.items()
            if location_ref_matches(str(target), str(key), location.label)
        ]
        if matches:
            resolved.append((str(target), matches))
    return resolved


###############################################################################
class EvidenceReader(Protocol):
    # -------------------------------------------------------------------------
    def get_summary(
        self, evidence_id: str, *, conversation_id: str | None = None
    ) -> Any: ...

    # -------------------------------------------------------------------------
    def get_payload(
        self, evidence_id: str, *, conversation_id: str | None = None
    ) -> tuple[Any, bytes] | None: ...


###############################################################################
class MapPlanService:
    TOOL_NAME = "apply_map_plan"

    # -------------------------------------------------------------------------
    def __init__(
        self,
        *,
        capability_registry: CapabilityRegistry,
        evidence_repository: EvidenceReader | AgentEvidenceRepository | None = None,
        session_builder: MapSessionBuilder | None = None,
        default_basemap_id: Callable[[], str] = lambda: (
            MapSettings().default_basemap_id
        ),
    ) -> None:
        self.capability_registry = capability_registry
        self.default_basemap_id = default_basemap_id
        self.evidence_repository = evidence_repository
        self.session_builder = session_builder or MapSessionBuilder(
            capability_registry=capability_registry
        )

    # -------------------------------------------------------------------------
    async def apply(
        self,
        plan: MapPlan,
        state: AgentRunState,
        context: ToolExecutionContext,
    ) -> ToolResult:
        started = time.perf_counter()
        active_session = state.active_map_session
        current_revision = (
            active_session.overlay_collection.revision if active_session else 0
        )
        if plan.expected_collection_revision != current_revision:
            return self._failure(
                context=context,
                started=started,
                error_type="state_conflict",
                code="stale_map_revision",
                message="The active map changed before this plan could be applied.",
                recovery="replan",
            )

        unresolved = (
            unresolved_route_targets(state) if _is_location_only_map(state) else []
        )
        if unresolved:
            # A location from an earlier turn must not stand in for a requested
            # place whose own resolution is missing, failed or ambiguous.
            return self._failure(
                context=context,
                started=started,
                error_type="state_conflict",
                code="target_not_resolved",
                message=(
                    f"'{unresolved[0]}' is not resolved. Resolve it with "
                    "resolve_geospatial_location first; if it is ambiguous, ask the "
                    "user which place they mean instead of mapping another place."
                ),
                recovery="choose_alternate_tool",
            )

        marked_locations: dict[str, Any] = {}
        for action in plan.actions:
            if not isinstance(action, MarkLocationsAction):
                continue
            for ref in action.location_refs:
                resolved = self._resolved_ref(ref, state)
                if resolved is None:
                    return self._failure(
                        context=context,
                        started=started,
                        error_type="state_conflict",
                        code="missing_location",
                        message=(
                            f"Resolve '{ref}' with resolve_geospatial_location "
                            "before marking it, then pass the returned location ref."
                        ),
                        recovery="choose_alternate_tool",
                    )
                marked_locations[ref] = resolved

        coordinate_labels = _is_location_only_map(state) and mentions_coordinates(
            state.user_message
        )
        ungrounded = None if coordinate_labels else _ungrounded_annotation(plan, state)
        if ungrounded is not None:
            return self._failure(
                context=context,
                started=started,
                error_type="semantic_validation",
                code="annotation_not_in_evidence",
                message=(
                    f"The marker label '{ungrounded}' has a number the retrieved data "
                    "does not contain. Label markers only with values from the evidence."
                ),
                recovery="correct_arguments",
            )

        location = self._location_for_plan(plan, state, active_session)
        if location is None:
            named = self._explicit_location_refs(plan)
            if named:
                # The model named a place it has not resolved yet; that is a
                # tool-order correction, not a question for the user.
                return self._failure(
                    context=context,
                    started=started,
                    error_type="state_conflict",
                    code="missing_location",
                    message=(
                        f"Resolve '{named[0]}' with resolve_geospatial_location "
                        "before fitting the map to it."
                    ),
                    recovery="choose_alternate_tool",
                )
            return self._failure(
                context=context,
                started=started,
                error_type="state_conflict",
                code="missing_location",
                message="A validated location is required before preparing a map.",
                recovery="request_user_input",
            )

        effective_actions = self._with_default_basemap(
            plan.actions,
            active_session=active_session,
            user_message=state.user_message,
            previous_user_message=next(
                (
                    str(message.get("content") or "")
                    for message in reversed(state.recent_messages)
                    if message.get("role") == "user"
                ),
                "",
            ),
        )
        if coordinate_labels:
            # A position label comes from the verified location for this
            # marker. Model-written labels can round or swap the axes.
            effective_actions = [
                action.model_copy(
                    update={
                        "annotations": {
                            ref: (
                                f"Latitude {marked_locations[ref].latitude:.4f}, "
                                f"longitude {marked_locations[ref].longitude:.4f}"
                            )
                            for ref in action.location_refs
                        }
                    },
                )
                if isinstance(action, MarkLocationsAction)
                else action
                for action in effective_actions
            ]
        if names_centre(state.user_message):
            # "Zoom in on the city centre" centres on the shown place, whatever
            # anchor the model chose.
            effective_actions = [
                action.model_copy(update={"anchor": "location"})
                if isinstance(action, SetViewportAction)
                and action.strategy == "zoom_in"
                else action
                for action in effective_actions
            ]
        if marked_locations and active_session is not None:
            # Markers annotate the map the user is looking at; re-fitting the
            # shown place would discard their zoom. The marker action widens
            # the view itself when a marker falls outside it.
            effective_actions = [
                action
                for action in effective_actions
                if not (
                    isinstance(action, SetViewportAction)
                    and action.strategy == "fit_location"
                )
            ]
        effective_plan = plan.model_copy(update={"actions": effective_actions})
        try:
            evidence = self._evidence_for_plan(effective_plan, state, context)
            effective_actions = self._bound_to_evidence_source(
                effective_actions, evidence
            )
            replaced = self._superseded_layer_removals(
                effective_actions, evidence, active_session, context
            )
            effective_actions = [
                *(
                    RemoveLayerAction(action="remove_layer", instance_id=old)
                    for old in replaced
                ),
                *_addressed_to_replacements(effective_actions, replaced),
            ]
            candidate = await self.session_builder.build(
                location=location,
                evidence=evidence,
                active_session=active_session,
                actions=effective_actions,
                current_view_bounds=json_object(
                    state.map_memory.get("current_view")
                ).get("bounds"),
                marked_locations=marked_locations,
            )
            candidate = self._annotate_scope_metadata(
                candidate,
                state=state,
                actions=effective_actions,
            )
            candidate = self._mark_empty_tiles_expected(candidate)
            derived_geometry = geometry_result(state)
            if (
                derived_geometry is not None
                and derived_geometry.status == "success"
                and not any(
                    item.visible
                    and item.descriptor.get("evidence_ref")
                    in derived_geometry.evidence_refs
                    for item in candidate.overlay_collection.instances
                )
            ):
                return self._failure(
                    context=context,
                    started=started,
                    error_type="semantic_validation",
                    code="requested_geometry_missing",
                    message="Show the requested geometry using the evidence_ref from its transform_evidence result.",
                    recovery="correct_arguments",
                )
            if (
                state.route is not None
                and len(state.route.target_refs) > 1
                and evidence
            ):
                candidate = viewport_covering_evidence(candidate, evidence)
            if self._valid_empty_data_only(state):
                payload = dict(candidate.payload)
                payload["result_status"] = "valid_empty"
                candidate = candidate.model_copy(
                    update={"payload": payload},
                    deep=True,
                )
            # Several requested places need one view that contains them all,
            # whatever the model's viewport actions framed.
            resolved_targets = _resolved_target_locations(state)
            candidate = viewport_covering_points(
                candidate,
                [
                    point
                    for _, matches in resolved_targets
                    for point in (
                        location_frame_points(matches[-1])
                        if len(resolved_targets) > 1
                        else [(matches[-1].longitude, matches[-1].latitude)]
                    )
                ],
            )
            # Data around a place can lie to one side of its centre. The browser
            # check needs the centre in view, so the view takes it in here.
            contract = presentation_contract(state, candidate)
            candidate = viewport_covering_points(
                candidate,
                [
                    (target.longitude, target.latitude)
                    for target in (contract.targets if contract is not None else [])
                    if not target.is_global
                    and target.location_type not in AREA_LOCATION_TYPES
                ],
            )
            outside = targets_outside_view(state, session_view_bbox(candidate))
            if outside:
                return self._failure(
                    context=context,
                    started=started,
                    error_type="semantic_validation",
                    code="targets_not_in_view",
                    message=(
                        "The map view must contain every requested place. Not in view: "
                        + ", ".join(outside)
                        + ". Fit the viewport so all requested places are visible."
                    ),
                    recovery="correct_arguments",
                )
        except MapPlanBuildError as exc:
            return self._failure(
                context=context,
                started=started,
                error_type=(
                    "state_conflict"
                    if exc.code
                    in {
                        "missing_location",
                        "unknown_evidence",
                        "failed_evidence",
                        "superseded_evidence",
                        "evidence_not_renderable",
                        "unknown_layer",
                        "viewport_bounds_unavailable",
                        "render_descriptor_unavailable",
                        "render_descriptor_invalid",
                    }
                    else "semantic_validation"
                ),
                code=exc.code,
                message=exc.message,
                recovery=(
                    "replan"
                    if exc.code
                    in {
                        "unknown_layer",
                        "viewport_bounds_unavailable",
                        "evidence_not_renderable",
                        "superseded_evidence",
                        "render_descriptor_unavailable",
                        "render_descriptor_invalid",
                    }
                    else "correct_arguments"
                ),
            )
        except Exception as exc:
            log_unexpected_failure(
                LOGGER,
                exc,
                stage="map_candidate_build",
                run_id=context.run_id or state.run_id,
                call_id=context.call_id,
            )
            return self._failure(
                context=context,
                started=started,
                error_type="invalid_tool_output",
                code="map_candidate_invalid",
                message="The map candidate could not be built from validated inputs.",
                recovery="terminal",
            )

        evidence_refs = [
            action.evidence_ref
            for action in effective_actions
            if isinstance(action, AddEvidenceLayerAction)
        ]
        layer_evidence = self._layer_evidence(evidence, set(evidence_refs), state)
        if _already_shown(state, candidate):
            # The committed map is exactly this candidate and still in the
            # user's view: rendering it again would change nothing, so the
            # presentation counts as delivered by the map already shown.
            state.render_verified = True
            return ToolResult(
                call_id=context.call_id,
                tool_name=self.TOOL_NAME,
                status="success",
                summary="The map already shows exactly this plan; nothing was re-rendered.",
                data={
                    "render_status": "already_shown",
                    "basemap_id": candidate.basemap_id,
                },
                evidence_refs=list(dict.fromkeys(evidence_refs)),
                metadata=ToolExecutionMetadata(
                    duration_ms=max(0, int((time.perf_counter() - started) * 1000)),
                    evidence_refs=list(dict.fromkeys(evidence_refs)),
                    layer_evidence=layer_evidence,
                ),
            )
        state.prepared_map_session = candidate
        # Once the browser commits a removal the old label is no longer
        # discoverable on the active map. Preserve its meaning on resume.
        layer_targets = [
            target
            for target in (state.route.target_refs if state.route else [])
            if state.active_map_session
            and spells_layer(target, state.active_map_session)
        ]
        summary = {
            **({"layer_targets": layer_targets} if layer_targets else {}),
            "map_candidate_id": candidate.session_id,
            "collection_revision": candidate.overlay_collection.revision,
            "basemap_id": candidate.basemap_id,
            "overlay_count": len(candidate.overlay_collection.instances),
            # The diff to the committed map; it is gone once the render commits.
            "layer_edits": layer_edit_count(state),
            "render_status": "awaiting_render",
            # What a correction after a failed render starts from.
            "layers": [
                action.model_dump(mode="json", exclude_none=True)
                for action in plan.actions
                if not isinstance(
                    action, (SetBasemapAction, SetViewportAction, MarkLocationsAction)
                )
            ],
        }
        return ToolResult(
            call_id=context.call_id,
            tool_name=self.TOOL_NAME,
            status="success",
            summary="A map candidate was prepared and is awaiting render acknowledgment.",
            data=summary,
            evidence_refs=list(dict.fromkeys(evidence_refs)),
            map_candidate_id=candidate.session_id,
            metadata=ToolExecutionMetadata(
                duration_ms=max(0, int((time.perf_counter() - started) * 1000)),
                evidence_refs=list(dict.fromkeys(evidence_refs)),
                layer_evidence=layer_evidence,
            ),
        )

    # -------------------------------------------------------------------------
    def _layer_evidence(
        self,
        evidence: list[AgentEvidenceEnvelope],
        layer_refs: set[str],
        state: AgentRunState,
    ) -> list[dict[str, Any]]:
        """Describe each layer's stored evidence for the completion checks.

        A layer may reuse evidence an earlier turn retrieved; these facts come
        from the evidence store, so the model cannot vouch for a place.
        """

        queries = state.route.capability_queries if state.route is not None else []
        layers: list[dict[str, Any]] = []
        for item in evidence:
            capability_id = str(item.summary.get("capability_id") or "")
            if item.evidence_ref not in layer_refs or not capability_id:
                continue
            query = item.summary.get("query")
            place: dict[str, Any] = (
                cast("dict[str, Any]", query) if isinstance(query, dict) else {}
            )
            layers.append(
                {
                    "evidence_ref": item.evidence_ref,
                    "capability_id": capability_id,
                    "result_type": item.summary.get("result_type"),
                    "result_status": item.summary.get("result_status"),
                    "location_refs": [
                        str(value)
                        for value in (
                            place.get("location_ref"),
                            place.get("resolved_location"),
                        )
                        if value
                    ],
                    "coverage": item.summary.get("coverage"),
                    "observation_time": item.provenance.get("observation_time"),
                    "covered_queries": self.capability_registry.covered_queries(
                        capability_id, queries
                    ),
                }
            )
        return layers

    # -------------------------------------------------------------------------
    def _bound_to_evidence_source(
        self, actions: list[MapAction], evidence: list[AgentEvidenceEnvelope]
    ) -> list[MapAction]:
        """Draw each evidence layer as the capability that produced it.

        The label, legend and attribution come from the layer's capability, so
        a mistaken capability id would credit the data to another source.
        """

        registry = self.session_builder.capability_registry
        sources = {
            item.evidence_ref: str(item.provenance.get("capability_id") or "")
            for item in evidence
        }
        renamed: dict[str, str] = {}
        bound: list[MapAction] = []
        for action in actions:
            if isinstance(action, AddEvidenceLayerAction):
                source = sources.get(action.evidence_ref, "")
                if (
                    source
                    and source != action.capability_id
                    and registry.get_capability(source) is not None
                ):
                    renamed[
                        f"evidence:{action.evidence_ref}:{action.capability_id}"
                    ] = f"evidence:{action.evidence_ref}:{source}"
                    action = action.model_copy(update={"capability_id": source})
            bound.append(action)
        return _addressed_to_replacements(bound, renamed)

    # -------------------------------------------------------------------------
    def _superseded_layer_removals(
        self,
        actions: list[MapAction],
        evidence: list[AgentEvidenceEnvelope],
        active_session: MapSession | None,
        context: ToolExecutionContext,
    ) -> dict[str, str]:
        """Map committed layers a new layer of the same query subject replaces.

        Returns ``{superseded instance id: replacing instance id}``.

        A follow-up that re-queries one capability for one place with another
        time window or filter must replace that earlier layer, not stack on it.
        A plan that manages layers itself (remove or keep-only) or adds several
        layers of one capability keeps the model's explicit choice.
        """

        repository = self.evidence_repository
        if active_session is None or repository is None:
            return {}
        if any(
            isinstance(action, (RemoveLayerAction, KeepOnlyLayersAction))
            for action in actions
        ):
            return {}
        added = [
            action for action in actions if isinstance(action, AddEvidenceLayerAction)
        ]
        capabilities = [action.capability_id for action in added]
        if len(set(capabilities)) != len(capabilities):
            return {}
        subjects = {
            item.evidence_ref: _query_subject(item.summary)
            for item in evidence
            if item.evidence_ref
        }
        removals: dict[str, str] = {}
        for instance in active_session.overlay_collection.instances:
            old_ref = str(instance.descriptor.get("evidence_ref") or "")
            if not old_ref:
                continue
            replacement = next(
                (
                    action
                    for action in added
                    if action.capability_id == instance.capability_id
                    and action.evidence_ref != old_ref
                ),
                None,
            )
            if replacement is None:
                continue
            old = repository.get_summary(
                old_ref, conversation_id=context.conversation_id
            )
            old_subject = _query_subject(dict(old.summary)) if old is not None else None
            if old_subject is not None and old_subject == subjects.get(
                replacement.evidence_ref
            ):
                removals[instance.instance_id] = (
                    f"evidence:{replacement.evidence_ref}:{replacement.capability_id}"
                )
        return removals

    # -------------------------------------------------------------------------
    @staticmethod
    def _valid_empty_data_only(state: AgentRunState) -> bool:
        """Mark a location-only candidate when data retrieval was valid-empty."""

        if state.route is not None and state.route.requires_geometry:
            result = geometry_result(state)
            return result is not None and result.status == "valid_empty"
        if state.route is not None and state.route.analysis is not None:
            transforms = [
                result
                for result in state.tool_results
                if result.tool_name == "transform_evidence"
            ]
            return bool(transforms) and transforms[-1].status == "valid_empty"
        data_results = [
            result
            for result in state.tool_results
            if result.tool_name == "execute_geospatial_capability"
        ]
        return bool(data_results) and all(
            result.status == "valid_empty" for result in data_results
        )

    # -------------------------------------------------------------------------
    @staticmethod
    def _annotate_scope_metadata(
        candidate: MapSession,
        *,
        state: AgentRunState,
        actions: list[Any],
    ) -> MapSession:
        """Carry validated route scope onto newly prepared evidence layers."""

        goal = state.goal
        if goal is None:
            return candidate
        evidence_refs = {
            str(action.evidence_ref)
            for action in actions
            if isinstance(action, AddEvidenceLayerAction)
            and str(action.evidence_ref).strip()
        }
        if not evidence_refs:
            return candidate
        temporal = dict(goal.temporal_scope or {})
        spatial = list(goal.spatial_scope or [])
        temporal_mode = str(temporal.get("mode") or "").strip()
        spatial_kind = str(spatial[0].get("kind") or "").strip() if spatial else ""
        if temporal_mode in {"", "none"} and not spatial_kind:
            return candidate
        instances: list[OverlayInstance] = []
        changed = False
        for instance in candidate.overlay_collection.instances:
            evidence_ref = str(instance.descriptor.get("evidence_ref") or "")
            if evidence_ref not in evidence_refs:
                instances.append(instance)
                continue
            descriptor = dict(instance.descriptor)
            if temporal_mode and temporal_mode != "none":
                descriptor["temporal_mode"] = temporal_mode
                if temporal.get("granularity") not in {None, "", "none"}:
                    descriptor["temporal_granularity"] = temporal["granularity"]
                for key in ("reference_time_iso", "start_time_iso", "end_time_iso"):
                    if temporal.get(key) is not None:
                        descriptor[key] = temporal[key]
            if spatial_kind:
                descriptor["analysis_scope"] = spatial_kind
            updated = instance.model_copy(update={"descriptor": descriptor}, deep=True)
            instances.append(updated)
            changed = changed or updated != instance
        if not changed:
            return candidate
        collection = candidate.overlay_collection.model_copy(
            update={"instances": instances}, deep=True
        )
        return candidate.model_copy(
            update={"overlay_collection": collection}, deep=True
        )

    # -------------------------------------------------------------------------
    def _mark_empty_tiles_expected(self, candidate: MapSession) -> MapSession:
        """Tell render validation which rasters are legitimately blank in places."""

        instances = [
            item.model_copy(
                update={"descriptor": {**item.descriptor, "empty_tiles_expected": True}}
            )
            if json_object(
                (self.capability_registry.get_capability(item.capability_id) or {}).get(
                    "metadata"
                )
            ).get("empty_tiles_expected")
            is True
            else item
            for item in candidate.overlay_collection.instances
        ]
        collection = candidate.overlay_collection.model_copy(
            update={"instances": instances}
        )
        return candidate.model_copy(update={"overlay_collection": collection})

    # -------------------------------------------------------------------------
    def _with_default_basemap(
        self,
        actions: list[Any],
        *,
        active_session: Any | None,
        user_message: str,
        previous_user_message: str = "",
    ) -> list[Any]:
        try:
            basemaps = self.capability_registry.list_basemaps()
        except AttributeError:
            basemaps = []
        requested = match_requested_basemap(user_message, basemaps)
        if requested is None and active_session is None:
            # Before the first map, a style named in the previous turn ("switch
            # to satellite", answered with "which place?") still applies.
            requested = match_requested_basemap(previous_user_message, basemaps)
        if any(isinstance(action, SetBasemapAction) for action in actions):
            # A style the user named outranks a different model-chosen basemap.
            if requested is None:
                return list(actions)
            return [
                action.model_copy(update={"capability_id": requested})
                if isinstance(action, SetBasemapAction)
                else action
                for action in actions
            ]
        if active_session is not None:
            if requested is None or requested == active_session.basemap_id:
                return list(actions)
            return [
                SetBasemapAction(action="set_basemap", capability_id=requested),
                *actions,
            ]
        return [
            SetBasemapAction(
                action="set_basemap",
                capability_id=requested or self._default_basemap_id(),
            ),
            *actions,
        ]

    # -------------------------------------------------------------------------
    def _default_basemap_id(self) -> str:
        available = {
            str(item.get("id") or "").strip()
            for item in self.capability_registry.list_basemaps()
        } - {""}
        preferred = (self.default_basemap_id(), MapSettings().default_basemap_id)
        return next(
            (basemap_id for basemap_id in preferred if basemap_id in available),
            min(available, default=preferred[-1]),
        )

    # -------------------------------------------------------------------------
    def _evidence_for_plan(
        self,
        plan: MapPlan,
        state: AgentRunState,
        context: ToolExecutionContext,
    ) -> list[AgentEvidenceEnvelope]:
        refs = [
            action.evidence_ref
            for action in plan.actions
            if isinstance(action, AddEvidenceLayerAction)
        ]
        for action in plan.actions:
            evidence_refs = getattr(action, "evidence_refs", [])
            refs.extend(str(item) for item in evidence_refs)
        ordered_refs = list(dict.fromkeys(refs))
        evidence: list[AgentEvidenceEnvelope] = []
        for ref in ordered_refs:
            if ref not in state.evidence_refs:
                raise MapPlanBuildError(
                    "unknown_evidence",
                    f"Evidence '{ref}' is not part of the current agent state. "
                    "Use an exact evidence_ref returned by a successful evidence-producing "
                    "tool; location refs and capability IDs are not evidence. "
                    "For a location-only map, omit add_evidence_layer and use "
                    "set_viewport with fit_location.",
                )
            repository = self.evidence_repository
            summary = (
                repository.get_summary(
                    ref,
                    conversation_id=context.conversation_id,
                )
                if repository is not None
                else None
            )
            if summary is None:
                evidence.append(
                    AgentEvidenceEnvelope(
                        ok=True,
                        status="available",
                        evidence_ref=ref,
                    )
                )
                continue
            if summary.status == "superseded":
                raise MapPlanBuildError(
                    "superseded_evidence",
                    f"Evidence '{ref}' is superseded and cannot be rendered. "
                    "Use a current successful evidence_ref.",
                )
            if summary.status == "failed":
                raise MapPlanBuildError(
                    "failed_evidence",
                    f"Evidence '{ref}' failed and cannot be rendered.",
                )
            if summary.status == "valid_empty":
                raise MapPlanBuildError(
                    "evidence_not_renderable",
                    f"Evidence '{ref}' is empty and cannot satisfy a requested map layer.",
                )
            if summary.map_eligibility != "renderable":
                raise MapPlanBuildError(
                    "evidence_not_renderable",
                    f"Evidence '{ref}' is not renderable; choose a successful "
                    "evidence result with map_eligibility='renderable'.",
                )
            if summary.kind not in {
                "vector",
                "derived",
                "raster_descriptor",
                "provider_layer_descriptor",
                "capability_result",
            }:
                raise MapPlanBuildError(
                    "evidence_not_renderable",
                    f"Evidence '{ref}' is not a supported vector or raster layer.",
                )
            payload: Any = None
            raw_payload = (
                repository.get_payload(
                    ref,
                    conversation_id=context.conversation_id,
                )
                if repository is not None
                else None
            )
            if raw_payload is not None:
                try:
                    payload = _bounded_render_payload(json.loads(raw_payload[1]))
                except TypeError, ValueError, json.JSONDecodeError:
                    payload = None
            if payload is None:
                raise MapPlanBuildError(
                    "evidence_not_renderable",
                    f"Evidence '{ref}' has no usable render payload.",
                )
            evidence.append(
                AgentEvidenceEnvelope(
                    ok=summary.status not in {"failed", "superseded"},
                    status=summary.status,
                    evidence_ref=summary.evidence_id,
                    summary=dict(summary.summary),
                    provenance=dict(summary.provenance),
                    map_eligibility=summary.map_eligibility,
                    payload=payload,
                )
            )
        return evidence

    # -------------------------------------------------------------------------
    @staticmethod
    def _location_for_plan(
        plan: MapPlan,
        state: AgentRunState,
        active_session: MapSession | None,
    ) -> Any | None:
        if active_session is not None and any(
            isinstance(action, MarkLocationsAction) for action in plan.actions
        ):
            # Marking places keeps the shown map as the subject unless the
            # reframe leaves it out of view (see MapSessionBuilder).
            return active_session.resolved_location
        explicit_refs = MapPlanService._explicit_location_refs(plan)
        if explicit_refs:
            location = MapPlanService._resolved_ref(explicit_refs[0], state)
            if location is None and active_session is not None:
                shown = active_session.resolved_location
                if location_ref_matches(explicit_refs[0], shown.label, shown.label):
                    return shown
            return location

        route = state.route
        if (
            route is not None
            and is_active_map_update(route, state)
            and active_session is not None
        ):
            return active_session.resolved_location
        route_target_refs = (
            list(route.spatial_scope.target_refs)
            if route is not None
            and route.spatial_scope is not None
            and route.spatial_scope.target_refs
            else list(route.target_refs)
            if route is not None
            else []
        )
        if route_target_refs:
            for target_ref in route_target_refs:
                location = MapPlanService._resolved_ref(str(target_ref), state)
                if location is not None:
                    return location
            if place_targets(route_target_refs, state) or active_session is None:
                return None
        if active_session is not None:
            return active_session.resolved_location
        return next(iter(state.location_refs.values()), None)

    # -------------------------------------------------------------------------
    @staticmethod
    def _explicit_location_refs(plan: MapPlan) -> list[str]:
        return [
            str(action.location_ref).strip()
            for action in plan.actions
            if isinstance(action, SetViewportAction)
            and action.location_ref
            and action.location_ref.strip()
        ]

    # -------------------------------------------------------------------------
    @staticmethod
    def _resolved_ref(ref: str, state: AgentRunState) -> Any | None:
        """Prefer the exactly keyed location, then a differently qualified one."""

        target = normalize_target_key(ref)
        exact = next(
            (
                location
                for key, location in state.location_refs.items()
                if normalize_target_key(str(key)) == target
            ),
            None,
        )
        return exact or next(
            (
                location
                for key, location in state.location_refs.items()
                if location_ref_matches(ref, str(key), location.label)
            ),
            None,
        )

    # -------------------------------------------------------------------------
    @staticmethod
    def _failure(
        *,
        context: ToolExecutionContext,
        started: float,
        error_type: Any,
        code: str,
        message: str,
        recovery: Any,
    ) -> ToolResult:
        error = ToolExecutionError(
            error_type=error_type,
            code=code,
            message=message,
            retryable=False,
            recovery=recovery,
        )
        return ToolResult(
            call_id=context.call_id,
            tool_name=MapPlanService.TOOL_NAME,
            status="failed",
            summary=message,
            error=error,
            metadata=ToolExecutionMetadata(
                duration_ms=max(0, int((time.perf_counter() - started) * 1000)),
            ),
        )


__all__ = ["MapPlanService"]


###############################################################################
def _bounded_render_payload(value: Any) -> Any:
    """Keep only the normalized feature payload required by the map client."""

    payload = json_object(value)
    render_payload = json_object(payload.get("render"))
    if render_payload:
        bounded_render = _bounded_render_payload(render_payload)
        if bounded_render is not None:
            return {"render": bounded_render}
    features = payload.get("features")
    if isinstance(features, list):
        features = cast(list[Any], features)
        return {key: child for key, child in payload.items() if key != "features"} | {
            "features": features[:5000]
        }
    descriptor_keys = {
        "renderingMode",
        "rendering_mode",
        "url",
        "tileUrl",
        "tile_url_template",
        "serviceUrl",
        "service_url",
        "source_url",
        "source_protocol",
        "layers",
        "layerId",
        "layer_id",
        "source_layer",
        "tileMatrixSet",
        "tile_matrix_set",
        "tile_size",
        "min_zoom",
        "max_zoom",
        "format",
        "version",
        "style",
        "crs",
        "time",
        "default_time",
        "attribution",
        "attribution_url",
        "bounds",
        "legend",
    }
    descriptor = {key: payload[key] for key in descriptor_keys if key in payload}
    return descriptor or None

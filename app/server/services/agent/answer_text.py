"""Text the server writes from run state: findings, notes, disclosures and answer checks."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from server.common.identifiers import location_ref_matches, mentions_coordinates
from server.common.typing import json_array, json_object
from server.contracts.geospatial import MapSession, OverlayInstance
from server.domain.agent.capability_route import AgentRunState
from server.domain.agent.map_plan import (
    PLACE_MARKERS_INSTANCE_ID,
    is_mark_locations_operation,
)
from server.domain.agent.capability_domains import CapabilityDomain
from server.domain.agent.tool_result import ToolResult
from server.services.agent.basemap_intent import (
    basemap_label,
    match_requested_basemaps,
    match_styled_basemaps,
    unsupported_basemap_styles,
)
from server.services.agent.final_answer_check import check_final_answer
from server.services.agent.completion import (
    describe_requirements,
    evidence_coordinates,
    evidence_numbers,
    imagery_only_note,
    key_names_variable,
    layer_edit_count,
    lost_data_obligations,
    lost_route_targets,
    map_layer_counts,
    needs_numeric_values,
    only_imagery_requested,
    prior_evidence_numbers,
)
from server.services.agent.tool_registry import (
    resolved_route_target_names,
    unresolved_route_targets,
)
from server.services.agent.run_obligations import (
    DISCOVERY_TOOLS,
    completion_summary,
    pending_native_requirements,
)
from server.services.geospatial.capability_registry import CapabilityRegistry

# Tools whose successful results are evidence worth listing in a fallback.
_EVIDENCE_TOOLS = frozenset(
    {
        "resolve_geospatial_location",
        "execute_geospatial_capability",
        "transform_evidence",
        "measure_geospatial",
    }
)

# A paragraph in which the model wrote its own "Not completed:" note.
_MODEL_LIMITATION_NOTE = re.compile(r"^\W*not completed\b", re.IGNORECASE)

# The answer already tells the user that its data is not the full set.
_INCOMPLETENESS_WORDING = re.compile(
    r"\b(?:incomplete|partial(?:ly)?|capped|truncated|cut off|sampled|at least|not (?:a |the )?(?:full|complete)|lower bound)\b",
    re.IGNORECASE,
)

# DeepSeek tool-call markup; models emit single or doubled full-width or ASCII bars.
_DSML_MARKUP = re.compile(r"<\s*/?\s*[｜|]{1,2}\s*dsml\s*[｜|]{1,2}", re.IGNORECASE)

_STATED_NUMBER = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?")

_LIMIT_LABELS = {
    "iteration_budget_exhausted": "iteration limit",
    "model_budget_exhausted": "model-call limit",
    "tool_budget_exhausted": "tool-call limit",
    "transition_budget_exhausted": "state-transition limit",
    "no_progress": "repetition guard",
    "run_deadline_exhausted": "run time limit",
}


###############################################################################
def _layer_count_text(count: tuple[int, int] | None) -> str:
    """ " (91 records)" for a complete layer, " (25 of 91 records shown)" for a cut one."""

    if count is None:
        return ""
    shown, total = count
    if shown < total:
        return f" ({shown} of {total} records shown)"
    return f" ({total} record{'s' if total != 1 else ''})"


###############################################################################
def sanitize_finalization_candidate(content: str | None) -> tuple[str, bool]:
    """Suppress raw DSML protocol text returned as ordinary content."""

    candidate = (content or "").strip()
    if _DSML_MARKUP.search(candidate):
        return "", True
    return candidate, False


###############################################################################
def _cell_counts(state: AgentRunState, layers: Sequence[OverlayInstance]) -> list[int]:
    """Records behind the drawn grid cells: per cell, their sum, and per source."""

    counts: list[int] = []
    for layer in layers:
        data = json_object(layer.descriptor.get("data"))
        cells = [
            json_object(json_object(item).get("properties"))
            for item in json_array(data.get("features"))
        ]
        values = [
            value
            for cell in cells
            if cell.get("cell_bbox") and isinstance(value := cell.get("count"), int)
        ]
        counts.extend([*values, sum(values)])
    if any(counts):
        # The top 10 of 117 cells still come from every record of the source.
        counts.extend(
            value
            for result in state.tool_results
            if isinstance(value := json_object(result.data).get("feature_count"), int)
        )
    return counts


###############################################################################
def answer_violations(state: AgentRunState, candidate: str) -> list[str]:
    """Claims in ``candidate`` that the run's verified facts contradict."""

    session = state.active_map_session
    route = state.route
    visible = (
        [item for item in session.overlay_collection.instances if item.visible]
        if session is not None
        else []
    )
    targets = [loc.label for loc in state.location_refs.values() if loc.label]
    others = [
        item.resolved_location.label
        for item in visible
        if item.resolved_location is not None and item.resolved_location.label
    ]
    if session is not None and session.resolved_location.label:
        others.append(session.resolved_location.label)
    on_map = session is not None or (
        route is not None and route.presentation in {"map", "both"}
    )
    layers = len(visible) if on_map else None
    map_requested = route is not None and route.presentation in {"map", "both"}
    features: int | None = None
    if on_map:
        observation = (
            state.render_observations[-1] if state.render_observations else None
        )
        held = {
            item.instance_id: len(
                json_array(json_object(item.descriptor.get("data")).get("features"))
            )
            for item in visible
        }
        # The browser counts what is in view; a layer it shows still holds the
        # features outside the view, so its own total is a true count too.
        counts = [
            max(value, held.get(str(item.get("overlay_id")), 0)) if value else 0
            for item in (observation.overlay_results if observation else [])
            if isinstance(value := item.get("rendered_feature_count"), int)
        ]
        # An earlier turn's empty map says nothing about a text answer's
        # "the two cities"; only a requested map is known to be empty.
        features = (
            sum(counts) if counts else (0 if not visible and map_requested else None)
        )
    summary = completion_summary(state)
    record_latitudes, record_longitudes = evidence_coordinates(state)
    return check_final_answer(
        candidate,
        target_names=targets,
        other_places=others,
        layer_count=layers,
        feature_count=features,
        unmet=pending_native_requirements(state),
        unresolved_targets=unresolved_route_targets(state),
        required_targets=[
            *resolved_route_target_names(state),
            *(
                item.answer_must_name
                for item in summary.obligations
                if item.answer_must_name
            ),
        ],
        undelivered=[
            item.label or item.obligation_id for item in summary.undelivered()
        ],
        map_rendered=(
            False
            if summary.map_state == "failed"
            or (map_requested and summary.map_state == "none")
            else None
        ),
        evidence_numbers=evidence_numbers(state),
        truncations=summary.truncations,
        layer_edits=layer_edit_count(state) if on_map else None,
        has_hidden_layers=(
            session is not None
            and len(visible) < len(session.overlay_collection.instances)
        ),
        cite_groups=[
            group
            for item in summary.obligations
            if item.kind in {"analysis", "location"} and item.status == "met"
            for group in item.cite_groups
        ],
        latitudes=[
            *(location.latitude for location in state.location_refs.values()),
            *record_latitudes,
        ],
        longitudes=[
            *(location.longitude for location in state.location_refs.values()),
            *record_longitudes,
        ],
        prior_numbers=prior_evidence_numbers(state),
        stated_numbers=[
            float(item) for item in _STATED_NUMBER.findall(state.user_message)
        ],
        cell_counts=_cell_counts(state, visible),
        render_settled=state.render_verified,
        imagery_unloaded=summary.map_state == "failed"
        and only_imagery_requested(state),
    )


###############################################################################
def with_disclosure(state: AgentRunState, text: str) -> str:
    """Append what the user did not get, unless the text already says it."""

    summary = completion_summary(state)
    lowered = text.casefold()
    summary.substitutions = [
        item
        for item in summary.substitutions
        if not (item[0].casefold() in lowered and item[2].casefold() in lowered)
    ]
    if _INCOMPLETENESS_WORDING.search(text):
        summary.incomplete_sources = []
    note = summary.disclosure()
    return f"{text.rstrip()}\n\n{note}" if note and note not in text else text


###############################################################################
def limitation_disclosure(state: AgentRunState, text: str) -> str:
    pending = pending_native_requirements(state)
    if not pending:
        return text
    # Name what is missing: unresolved places, places and datasets whose
    # sources failed for good.
    unresolved = list(
        dict.fromkeys(
            [
                *unresolved_route_targets(state),
                *lost_route_targets(state),
                *lost_data_obligations(state),
            ]
        )
    )
    note = (
        f"Not completed: {describe_requirements(pending)}"
        + (f" ({', '.join(unresolved)})" if unresolved else "")
        + "."
    )
    gap = imagery_only_note(state)
    if gap:
        note = f"{note} {gap}"
    if note in text:
        return text
    # The verified note replaces the model's own, so it is said once.
    paragraphs = [
        part
        for part in re.split(r"\n\s*\n", text.strip())
        if not _MODEL_LIMITATION_NOTE.match(part.strip())
    ]
    kept = "\n\n".join(paragraphs).rstrip()
    return f"{kept}\n\n{note}" if kept else note


###############################################################################
def limit_stop_text(
    state: AgentRunState, registry: CapabilityRegistry, candidate: str, stop_reason: str
) -> str:
    """An answer (or the gathered findings) plus what the limit left unfinished."""

    candidate = candidate or _gathered_findings(state, registry)
    limit_label = _LIMIT_LABELS.get(stop_reason, "execution limit")
    pending = pending_native_requirements(state, include_render=False)
    if state.render_retry_exhausted:
        suffix = (
            "The map renderer did not produce a verified result after "
            f"{state.render_attempts} attempt(s); the previous map remains "
            "available."
        )
    elif pending:
        suffix = (
            f"The {limit_label} was reached before the request was complete: "
            + describe_requirements(pending)
            + "."
        )
    else:
        suffix = f"The {limit_label} was reached before completion could be verified."
    final = candidate.rstrip()
    return f"{final}\n\n{suffix}" if final else suffix


###############################################################################
def with_findings(
    state: AgentRunState, registry: CapabilityRegistry, message: str
) -> str:
    """Prefix a model-side failure with findings the run already verified."""

    findings = _gathered_findings(state, registry)
    return f"{findings}\n\n{message}" if findings else message


###############################################################################
def _gathered_findings(state: AgentRunState, registry: CapabilityRegistry) -> str:
    """Deterministic findings from the evidence already retrieved, if any."""

    findings = evidence_findings(state)
    summary = evidence_summary(state, registry)
    return "\n\n".join(item for item in (findings, summary) if item)


###############################################################################
def evidence_findings(state: AgentRunState) -> str:
    """List the leading derived records (name and values) of the run."""

    result = next(
        (
            item
            for item in reversed(state.tool_results)
            if item.tool_name == "transform_evidence"
            and item.status == "success"
            and isinstance(item.data, dict)
            and item.data.get("preview")
        ),
        None,
    )
    obligations = completion_summary(state).obligations
    if any(item.kind == "location" and item.values for item in obligations):
        # A coordinate lookup's coordinates are its answer.
        return completion_summary(state).value_lines()
    analysis = [item for item in obligations if item.kind == "analysis"]
    if analysis and (
        result is None
        or any(item.status != "met" or len(item.cite_groups) > 1 for item in analysis)
    ):
        # Records of an unfinished analysis are not its answer, nor are
        # leading fields the answer to a comparison: state the figures the
        # obligations delivered (disclosure names the rest).
        return completion_summary(state).value_lines()
    if result is None:
        return discovery_findings(state)
    metric = (
        state.route.analysis.metric if state.route and state.route.analysis else None
    )
    data = json_object(result.data)
    records = json_array(data.get("preview"))
    lines: list[str] = []
    heading = "Top results:"
    if (matched := data.get("joined_record_count")) is not None:
        heading = f"{matched} of {data.get('record_count')} records matched:"
        records = [item for item in records if _record_values(item).get("joined_count")]
    for item in records[:5]:
        values = _record_values(item)
        # A record's own name is more specific than the place its
        # request targeted (source_place only separates compared sets).
        label = str(
            values.get("place_label")
            or values.get("name")
            or values.get("label")
            or values.get("source_place")
            or ""
        ).strip()
        measures = [
            f"{key.replace('_', ' ')} {value:g}"
            for key, value in sorted(
                values.items(),
                key=lambda pair: not key_names_variable(pair[0], metric),
            )
            if isinstance(value, (int, float))
            and not isinstance(value, bool)
            and key.removeprefix("join_")
            not in {"latitude", "longitude", "id", "elevation", "joined_count"}
        ][:2]
        event_time = values.get("time")
        if values.get("category") == "earthquake" and isinstance(event_time, str):
            measures.append(event_time.replace("T", " ").replace("Z", " UTC"))
        if label or measures:
            lines.append(f"- {label or 'record'}: {', '.join(measures)}".rstrip(": "))
    return "\n".join([heading, *lines]) if lines else ""


###############################################################################
def _record_values(item: object) -> dict[str, Any]:
    record = json_object(item)
    return json_object(record.get("properties")) or record


###############################################################################
def discovery_findings(state: AgentRunState) -> str:
    """List the sources a catalog-discovery question found.

    When the question is which data exists, the discovered capabilities
    are the answer; a resolved place alone never is.
    """

    if state.goal is None or state.goal.operation != "discover_available_map_data":
        return ""
    result = next(
        (
            item
            for item in reversed(state.tool_results)
            if item.tool_name in DISCOVERY_TOOLS and item.status == "success"
        ),
        None,
    )
    if result is None:
        return ""
    if result.tool_name == "discover_geospatial_provider_layers":
        layers = json_array(json_object(result.data).get("layers"))
        identifiers = [
            str(layer_id)
            for layer in layers
            if (layer_id := json_object(layer).get("layer_id"))
        ]
        return "Provider layers: " + ", ".join(identifiers) if identifiers else ""
    lines = [
        f"- {entry.get('name') or entry.get('id')}: {str(entry.get('summary') or '').strip()}".rstrip(
            ": "
        )
        for entry in (
            json_object(raw)
            for raw in json_array(json_object(result.data).get("capabilities"))[:8]
        )
    ]
    return "Available sources:\n" + "\n".join(lines) if lines else ""


###############################################################################
def evidence_summary(state: AgentRunState, registry: CapabilityRegistry) -> str:
    """List what the run established when no model synthesis is available."""

    lines = [
        f"- {result.summary.strip()}"
        + (
            f" (source: {result.metadata.provider_id})"
            if result.metadata.provider_id
            else ""
        )
        + (forecast_values(result) or record_values(result))
        for result in state.tool_results
        if result.status in {"success", "partial", "valid_empty"}
        and result.tool_name in _EVIDENCE_TOOLS
        and result.summary.strip()
        and not (
            needs_numeric_values(state) and result.metadata.result_type == "raster"
        )
    ]
    sections = (
        ("Results gathered so far:", lines[-8:]),
        ("Sources that match but cannot be used:", _blocked_sources(state, registry)),
    )
    return "\n\n".join(
        "\n".join((title, *entries)) for title, entries in sections if entries
    )


###############################################################################
def forecast_values(result: ToolResult) -> str:
    """Range of each hourly variable a forecast result carries.

    A fallback answer that only says a forecast was returned does not
    answer the question it was fetched for.
    """

    data = json_object(result.data)
    rows = [json_object(row) for row in json_array(data.get("hourly_forecast"))]
    units = json_object(data.get("units"))
    parts: list[str] = []
    for name in dict.fromkeys(key for row in rows for key in row if key != "time"):
        values = [
            float(value)
            for row in rows
            if isinstance(value := row.get(name), (int, float))
            and not isinstance(value, bool)
        ]
        if values:
            unit = units.get(name)
            suffix = f" {unit}" if isinstance(unit, str) else ""
            parts.append(
                f"{name.replace('_', ' ')} {min(values):g} to {max(values):g}{suffix}"
            )
    window = ""
    if rows and data.get("forecast_window_start") and data.get("forecast_window_end"):
        window = f" between {data['forecast_window_start']} and {data['forecast_window_end']}"
    return f": {', '.join(parts[:8])}{window}" if parts else ""


###############################################################################
def record_values(result: ToolResult) -> str:
    """Feed identifiers or measurements available in the bounded preview."""

    data = json_object(result.data)
    records = json_array(data.get("feature_preview"))
    if isinstance(count := data.get("feed_count"), int) and count:
        ids = [str(ref) for row in records if (ref := json_object(row).get("id"))]
        if ids:
            return f": feed IDs ({len(ids)} of {count} returned) " + ", ".join(ids)
    if len(records) != 1 or data.get("feature_count") != 1:
        return ""
    units = json_object(data.get("units"))
    parts = [
        f"{name.replace('_', ' ')} {value:g}"
        + (f" {units[name]}" if isinstance(units.get(name), str) else "")
        for name, value in json_object(records[0]).items()
        if isinstance(value, (int, float))
        and not isinstance(value, bool)
        and name not in {"id", "latitude", "longitude"}
    ]
    return f": {', '.join(parts[:8])}" if parts else ""


###############################################################################
def _blocked_sources(state: AgentRunState, registry: CapabilityRegistry) -> list[str]:
    """Name the gated sources discovery found when no data was retrieved."""

    if any(
        result.tool_name == "execute_geospatial_capability"
        and result.status in {"success", "partial"}
        for result in state.tool_results
    ):
        return []
    blocked: dict[str, str] = {}
    for result in state.tool_results:
        if result.tool_name != "discover_geospatial_capabilities":
            continue
        diagnostics = json_object(json_object(result.data).get("diagnostics"))
        for item in json_array(diagnostics.get("unavailable")):
            entry = json_object(item)
            identifier = str(entry.get("capability_id") or "")
            capability = registry.get_capability(identifier) or {}
            reason = str(entry.get("reason") or "").rstrip(".")
            blocked[identifier] = f"- {capability.get('name') or identifier}: {reason}."
    return list(blocked.values())


###############################################################################
def verified_map_state_summary(state: AgentRunState) -> str | None:
    """Ground map-lifecycle narration in the committed browser state."""

    route = state.route
    session = state.active_map_session
    if (
        route is None
        or route.primary_domain is not CapabilityDomain.MAP_STATE
        or session is None
    ):
        return None

    basemap = session.basemap or {}
    basemap_label = str(
        basemap.get("label") or basemap.get("name") or session.basemap_id
    ).strip()
    visible = [
        str(instance.label or instance.capability_id).strip()
        for instance in session.overlay_collection.instances
        if instance.visible
    ]
    hidden = [
        str(instance.label or instance.capability_id).strip()
        for instance in session.overlay_collection.instances
        if not instance.visible
    ]
    visible_text = ", ".join(item for item in visible if item) or "none"
    framed = session.resolved_location.label
    # Name the place only when this request asked for it, not a view
    # carried over from an earlier turn.
    requested = framed and any(
        location_ref_matches(str(target), str(key), item.label)
        for target in route.target_refs
        for key, item in state.location_refs.items()
        if item.label == framed
    )
    summary = (
        "Map state update verified in the browser. "
        + (f"The map is framed on {framed}. " if requested else "")
        + f"Basemap: {basemap_label}. Visible overlays: {visible_text}."
    )
    if hidden:
        hidden_text = ", ".join(item for item in hidden if item)
        if hidden_text:
            summary += f" Hidden retained overlays: {hidden_text}."
    return summary


###############################################################################
def fallback_answer(state: AgentRunState, registry: CapabilityRegistry) -> str:
    """Answer from the run's verified results when the model gave no usable text."""

    return (
        evidence_findings(state)
        or evidence_summary(state, registry)
        or (
            verified_map_fallback(state)
            if state.active_map_session is not None and state.render_verified
            else ""
        )
    )


###############################################################################
def verified_map_fallback(state: AgentRunState) -> str:
    """Name what the verified map shows when the model returned no text."""

    session = state.active_map_session
    if session is None:
        return "The map was updated and confirmed in the browser."
    places = [spellings[0] for spellings in resolved_route_target_names(state)]
    place = " and ".join(places) if places else session.resolved_location.label
    basemap = session.basemap or {}
    basemap_label = str(
        basemap.get("label") or basemap.get("name") or session.basemap_id
    ).strip()
    counts = map_layer_counts(state, session)
    layers = [
        label + _layer_count_text(counts.get(instance.instance_id))
        for instance in session.overlay_collection.instances
        if instance.visible
        and (label := str(instance.label or instance.capability_id).strip())
    ]
    marked = _marked_place_names(session)
    if marked and (
        len(layers) == 1
        or (state.route and is_mark_locations_operation(state.route.operation))
    ):
        # A marking turn keeps the shown place; name what was added to it.
        text = (
            f"Marked {len(marked)} place{'s' if len(marked) != 1 else ''} on the map: "
        )
        return text + ", ".join(marked) + "."
    text = "The map now shows " + (place or "the requested area")
    text += f" on the {basemap_label} basemap" if basemap_label else ""
    text += f" with {', '.join(layers)}." if layers else "."
    identified = [
        value
        for item in completion_summary(state).obligations
        if item.kind == "identification" and item.status == "met"
        for value in item.values
    ]
    if identified:
        text += f" Identified place: {'; '.join(identified)}."
    findings = evidence_findings(state)
    return f"{text}\n\n{findings}" if findings else text


###############################################################################
def _marked_place_names(session: MapSession) -> list[str]:
    instance = next(
        (
            item
            for item in session.overlay_collection.instances
            if item.instance_id == PLACE_MARKERS_INSTANCE_ID and item.visible
        ),
        None,
    )
    if instance is None:
        return []
    features = json_array(json_object(instance.descriptor.get("data")).get("features"))
    return [
        name
        for feature in features
        if (
            name := str(
                json_object(json_object(feature).get("properties")).get("name") or ""
            ).strip()
        )
    ]


###############################################################################
def requested_coordinates_note(state: AgentRunState, final: str) -> str | None:
    """State the mapped place's coordinates when asked for and not yet given."""

    session = state.active_map_session
    if session is None or not mentions_coordinates(state.user_message):
        return None
    location = session.resolved_location
    if f"{location.latitude:.2f}" in final and f"{location.longitude:.2f}" in final:
        return None
    return (
        f"Coordinates of {location.label}: latitude {location.latitude:.4f}, "
        f"longitude {location.longitude:.4f}."
    )


###############################################################################
def empty_raster_note(state: AgentRunState) -> str | None:
    """Say so when a verified raster overlay drew nothing in the view."""

    session = state.prepared_map_session or state.active_map_session
    if session is None or not state.render_observations:
        return None
    empty = {
        item.get("capability_id")
        for item in state.render_observations[-1].overlay_results
        if item.get("raster_nontransparent_pixel_count") == 0
    }
    labels = [
        item.label
        for item in session.overlay_collection.instances
        if item.capability_id in empty
    ]
    if not labels:
        return None
    return f"Note: {', '.join(labels)} loaded, but there is nothing to draw in the current view."


###############################################################################
def basemap_mismatch_note(
    state: AgentRunState, registry: CapabilityRegistry
) -> str | None:
    """Disclose when the rendered basemap differs from the one the user named."""

    session = state.prepared_map_session or state.active_map_session
    if session is None:
        return None
    basemaps = registry.list_basemaps()
    shows_data = any(
        instance.descriptor.get("evidence_ref")
        for instance in session.overlay_collection.instances
    )
    match = match_styled_basemaps if shows_data else match_requested_basemaps
    requested = match(state.user_message, basemaps)
    labels = {str(item.get("id")): basemap_label(item) for item in basemaps}
    rendered = labels.get(session.basemap_id, session.basemap_id)
    if len(requested) > 1:
        named = " and ".join(labels.get(item, item) for item in requested)
        return (
            f"Note: you asked for {named}, but a map shows one basemap, "
            f"so it uses {rendered}."
        )
    unsupported = unsupported_basemap_styles(state.user_message)
    if unsupported and not requested:
        return (
            f"Note: {' '.join(unsupported)} basemaps are not available, so the "
            f"map uses {rendered}. Available basemaps: {', '.join(labels.values())}."
        )
    if not requested or requested[0] == session.basemap_id:
        return None
    return (
        f"Note: you asked for {labels.get(requested[0], requested[0])}, "
        f"but the map uses {rendered}."
    )

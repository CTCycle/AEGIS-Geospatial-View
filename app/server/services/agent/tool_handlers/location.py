"""Native location resolution handler."""

from __future__ import annotations

import logging
import time
import re

from pydantic import ValidationError

from server.common.logging_handlers import log_unexpected_failure
from server.common.identifiers import (
    HEMISPHERE_PAIR_RE,
    MINUS_SIGNS,
    LABELED_COORDINATE_PAIR_RE,
    coordinate_values,
    hemisphere_pair_values,
    location_ref_matches,
    parse_coordinate_pair,
)
from server.common.typing import json_object
from server.contracts.geospatial import ClientMapView
from server.contracts.location import LocationSignal
from server.domain.agent.decision import ClarificationRequest, ResolvedLocation
from server.domain.agent.capability_route import AgentRunState, names_data_subject
from server.domain.agent.tool_result import (
    ToolExecutionError,
    ToolExecutionMetadata,
    ToolResult,
)
from server.services.agent.location_resolver import (
    NO_CANDIDATE_REASON,
    LocationResolver,
)
from server.services.agent.tool_definitions import ResolveLocationInput
from server.services.geospatial.nominatim import GeocoderUnavailableError


_LOCATION_TYPES = frozenset(
    {
        "address",
        "airport",
        "city",
        "country",
        "coordinates",
        "administrative_geometry",
        "feature",
        "landmark",
        "poi",
        "region",
        "macro_region",
        "river",
        "road",
        "street",
        "station",
        "neighborhood",
        "district",
        "municipality",
        "county",
        "province",
        "state",
    }
)

LOGGER = logging.getLogger(__name__)

# An untyped name defaults to a settlement lookup. A landmark match replaces it
# only when it is a different place and clearly more prominent, as for
# "Colosseum" (Rome) against the Queensland locality of the same name.
_LANDMARK_CONFIDENCE_MARGIN = 0.05
_DISTINCT_PLACE_DEGREES = 0.02

# Reserved target for "this area" requests: the viewport the user sees.
_CURRENT_VIEW_NAMES = frozenset({"current map view", "current view"})
CURRENT_VIEW_LABEL = "Current map view"
CURRENT_VIEW_SOURCE = "client_map_view"

_MONTH_BEFORE_RE = re.compile(
    r"\b(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|"
    r"aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?"
    r"\s+(?:\d{1,2}(?:st|nd|rd|th)?\s*(?:to|until|through|thru|and|[-–—/])\s*)?$",
    re.IGNORECASE,
)
_ROAD_TYPES = frozenset(
    {
        "motorway",
        "trunk",
        "primary",
        "secondary",
        "tertiary",
        "residential",
        "unclassified",
        "service",
        "pedestrian",
        "footway",
    }
)
_DIRECTIONAL_PLACE_RE = re.compile(
    r"^(?:the\s+)?(?P<direction>northern|southern|eastern|western)\s+(?P<name>\S.*)$",
    re.IGNORECASE,
)
_CENTRAL_PLACE_RE = re.compile(
    r"^(?:the\s+)?(?:central|downtown|(?:city\s+)?(?:centre|center|heart)\s+of)\s+(?P<name>\S.*)$",
    re.IGNORECASE,
)
# "Zurich city centre", "Bern old town": a bare "centre" is left alone because
# it is also part of names ("Pompidou Centre").
_CENTRAL_SUFFIX_RE = re.compile(
    r"^(?P<name>\S.*?)\s+(?:(?:city|town|historic)\s+(?:centre|center)|downtown|old\s+town)$",
    re.IGNORECASE,
)
_NEAR_PLACE_RE = re.compile(r"^(?P<name>\S.*?)\s+near\s+\S.*$", re.IGNORECASE)
_COORDINATE_PAIR_SEARCH_RE = re.compile(
    r"(?<![\d.])"
    r"(?P<latitude>[+-]?(?:\d+(?:\.\d*)?|\.\d+))"
    r"\s*(?:\xB0\s*|degrees?\s*)?(?P<latitude_hemisphere>[NS])?\s*[,;]\s*"
    r"(?P<longitude>[+-]?(?:\d+(?:\.\d*)?|\.\d+))"
    r"\s*(?:\xB0\s*|degrees?\s*)?(?P<longitude_hemisphere>[EW])?"
    r"(?![\d])",
    re.IGNORECASE,
)


###############################################################################
class LocationToolHandler:
    # -------------------------------------------------------------------------
    def __init__(self, *, resolver: LocationResolver) -> None:
        self.resolver = resolver

    # -------------------------------------------------------------------------
    async def resolve(
        self,
        request: ResolveLocationInput,
        state: AgentRunState,
    ) -> ToolResult:
        started = time.perf_counter()
        target_key = _target_key(request)
        if request.query is None and request.target_id in state.location_refs:
            location = await self._identified(
                state, target_key, state.location_refs[request.target_id]
            )
            state.location_refs[request.target_id] = location
            return _success(
                location=location,
                target_key=target_key,
                started=started,
            )
        # The native model may use target_id for the initial route target,
        # before any location reference has been stored. Treat that value as
        # the first resolver query; subsequent calls still use target_id as a
        # state reference through the early return above.
        query = (request.query or request.target_id or "").strip()
        if not query:
            return _failure(
                code="unknown_location_target",
                message="The requested location target is not in the current state.",
                recovery="request_user_input",
                started=started,
            )
        if " ".join(query.casefold().replace("_", " ").split()) in _CURRENT_VIEW_NAMES:
            location = _current_view_location(state)
            if location is None:
                return _failure(
                    code="current_view_unavailable",
                    message=(
                        "The current map view is not available; name the area "
                        "to search instead."
                    ),
                    recovery="request_user_input",
                    started=started,
                )
            state.location_refs[target_key] = location
            return _success(location=location, target_key=target_key, started=started)
        if state.route is not None and names_data_subject(query, state.route):
            return _failure(
                code="not_a_place",
                message=(
                    f'"{query}" names the requested data, not a place. Resolve '
                    "only the place the user named, or World for a global request."
                ),
                recovery="correct_arguments",
                started=started,
            )
        query_values = coordinate_values(query)
        if query_values is None:
            query = _retain_user_stated_location_components(query, state.user_message)

        expected_type = str(request.expected_location_type or "city").casefold()
        if expected_type not in _LOCATION_TYPES:
            return _failure(
                code="invalid_location_type",
                message=(f"Unsupported canonical location type: {expected_type}."),
                recovery="correct_arguments",
                started=started,
            )

        coordinates = parse_coordinate_pair(query)
        coordinate_source = "model"
        text_coordinate_match = _search_text_coordinates(state.user_message)
        text_coordinates = _coordinates_from_match(text_coordinate_match)
        labeled_values = (
            coordinate_values(text_coordinate_match.group(0))
            if text_coordinate_match is not None
            and text_coordinate_match.re is LABELED_COORDINATE_PAIR_RE
            else None
        )
        if (
            labeled_values is not None
            and (state.route is None or len(state.route.target_refs) <= 1)
            and query_values in (labeled_values, labeled_values[::-1])
        ):
            # Axis labels in the request outrank a reversed model paraphrase.
            coordinates = text_coordinates
            coordinate_source = "text"
        elif coordinates is None and text_coordinate_match is not None:
            coordinates = text_coordinates
            coordinate_source = "text"
        if coordinates is None:
            invalid_coordinate_text: str | None = None
            if coordinate_source == "text" and text_coordinate_match is not None:
                invalid_coordinate_text = (
                    text_coordinate_match.group(0).strip().rstrip(".,;")
                )
            elif query_values is not None:
                invalid_coordinate_text = query
            if invalid_coordinate_text is not None:
                return _failure(
                    code="invalid_coordinates",
                    message=(
                        f'"{invalid_coordinate_text}" is outside coordinate bounds. '
                        "Latitude must be between -90 and 90, and longitude "
                        "must be between -180 and 180. Provide a valid pair "
                        "or a place name."
                    ),
                    recovery="request_user_input",
                    semantic_outcome="failed",
                    data={
                        "resolution_status": "invalid_coordinates",
                        "query": invalid_coordinate_text,
                        "latitude_bounds": [-90, 90],
                        "longitude_bounds": [-180, 180],
                    },
                    started=started,
                )
        if coordinates is not None:
            latitude, longitude = coordinates
            signal = LocationSignal(
                signal_type="coordinates",
                raw_value=f"{latitude:g}, {longitude:g}",
                normalized_value=f"{latitude:g}, {longitude:g}",
                latitude=latitude,
                longitude=longitude,
                confidence=1.0,
                source=coordinate_source,  # type: ignore[arg-type]
            )
        else:
            signal_type = expected_type
            signal = LocationSignal(
                signal_type=signal_type,  # type: ignore[arg-type]
                raw_value=query,
                normalized_value=query,
                confidence=1.0,
                source="model",
            )
        memory_snapshot = _memory_snapshot(state)
        try:
            result = await self._resolve_signal(
                signal,
                memory_snapshot,
                state,
                untyped=request.expected_location_type is None and coordinates is None,
            )
        except GeocoderUnavailableError:
            # An outage is not an unknown place: asking the user to rephrase
            # would blame the name.
            return _failure(
                code="location_service_unavailable",
                message=(
                    f'The place lookup service did not respond, so "{query}" '
                    "could not be looked up. It can be retried, or coordinates "
                    "can be used instead."
                ),
                recovery="retry_transport",
                semantic_outcome="failed",
                started=started,
            )
        if isinstance(result, ClarificationRequest):
            return _failure(
                code="clarification_required",
                message=result.question,
                recovery="request_user_input",
                semantic_outcome="ambiguous",
                data={
                    "resolution_status": "ambiguous",
                    "question": result.question,
                    "reason": result.reason,
                    "missing_fields": list(result.missing_fields),
                    "options": list(result.options),
                },
                started=started,
            )
        result = await self._identified(state, target_key, result)
        state.location_refs[target_key] = result
        return _success(location=result, target_key=target_key, started=started)

    # -------------------------------------------------------------------------
    async def _resolve_signal(
        self,
        signal: LocationSignal,
        memory_snapshot: dict[str, object],
        state: AgentRunState,
        *,
        untyped: bool,
    ) -> ResolvedLocation | ClarificationRequest:
        query = signal.raw_value
        described = _described_place(query)

        def names_a_road(place: ResolvedLocation) -> bool:
            # A street called "Central" is not what "central Zurich" describes.
            return described is not None and place.location_type in _ROAD_TYPES

        async def retry(name: str, kind: str) -> ResolvedLocation | None:
            retried = await self.resolver.resolve_location_signals(
                [
                    signal.model_copy(
                        update={
                            "signal_type": kind,
                            "raw_value": name,
                            "normalized_value": name,
                        }
                    )
                ],
                memory_snapshot,
            )
            if isinstance(retried, ResolvedLocation) and not names_a_road(retried):
                return retried
            return None

        if described is not None and _names_centre_of(query):
            # Free text ("Zurich city centre", "downtown Zurich") is geocoded
            # as a name and lands on any business that carries those words, so
            # the city the phrase points at is looked up first.
            for kind in (signal.signal_type, "city"):
                centre = await retry(described[0], kind)
                if centre is not None:
                    return centre
        result = await self.resolver.resolve_location_signals([signal], memory_snapshot)
        if isinstance(result, ResolvedLocation):
            if untyped:
                result = await self._prefer_prominent_landmark(
                    query, result, memory_snapshot, state
                )
            if not names_a_road(result):
                return result
        elif result.reason != NO_CANDIDATE_REASON:
            return result
        attempts: list[tuple[str, str, str | None]] = []
        if untyped:
            # The untyped default is "city"; a country or region ("Italy")
            # or a named site never matches it. Ambiguities still ask.
            attempts = [
                (query, "administrative_geometry", None),
                (query, "landmark", None),
            ]
        if described is not None:
            name, direction = described
            # The geocoder indexes names, not descriptions of them.
            attempts += [
                (name, kind, direction)
                for kind in (
                    ("administrative_geometry", "city")
                    if direction
                    else (signal.signal_type, "city")
                )
            ]
        for name, kind, direction in attempts:
            retried = await retry(name, kind)
            if retried is not None:
                return _directional_part(retried, direction) if direction else retried
        return result

    # -------------------------------------------------------------------------
    async def _identified(
        self, state: AgentRunState, target_key: str, location: ResolvedLocation
    ) -> ResolvedLocation:
        """Reverse-geocode a coordinate target the request asks to identify.

        Only an identification obligation naming this target (or naming no
        target) asks for the place's name; other coordinates stay bare.
        """

        if location.location_type != "coordinates" or location.reverse_geocoded_name():
            return location
        obligations = state.goal.obligations if state.goal is not None else []
        if not any(
            item.kind == "identification"
            and (
                not item.target_ids
                or any(
                    location_ref_matches(target, target_key, location.label)
                    for target in item.target_ids
                )
            )
            for item in obligations
        ):
            return location
        return await self.resolver.reverse_geocode(location) or location

    # -------------------------------------------------------------------------
    async def _prefer_prominent_landmark(
        self,
        query: str,
        settlement: ResolvedLocation,
        memory_snapshot: dict[str, object],
        state: AgentRunState,
    ) -> ResolvedLocation:
        signal = LocationSignal(
            signal_type="landmark",
            raw_value=query,
            normalized_value=query,
            confidence=1.0,
            source="model",
        )
        try:
            landmark = await self.resolver.resolve_location_signals(
                [signal], memory_snapshot
            )
        except Exception as exc:
            # The settlement already resolved; a failed second look keeps it.
            log_unexpected_failure(
                LOGGER,
                exc,
                stage="landmark_lookup",
                level=logging.WARNING,
                run_id=state.run_id or state.request_id,
            )
            return settlement
        if not isinstance(landmark, ResolvedLocation):
            return settlement
        distance = abs(landmark.latitude - settlement.latitude) + abs(
            landmark.longitude - settlement.longitude
        )
        if (
            distance > _DISTINCT_PLACE_DEGREES
            and landmark.confidence
            > settlement.confidence + _LANDMARK_CONFIDENCE_MARGIN
        ):
            return landmark
        return settlement


###############################################################################
def _described_place(query: str) -> tuple[str, str | None] | None:
    """Return the name inside a described place and the part of it meant.

    "central Bologna" is Bologna, "Potomac River near Washington" is the
    Potomac River, and "northern India" is the northern half of India.
    """

    if match := _DIRECTIONAL_PLACE_RE.match(query):
        return match.group("name").strip(), match.group("direction").casefold()
    if match := _CENTRAL_PLACE_RE.match(query):
        return match.group("name").strip(), None
    if match := _CENTRAL_SUFFIX_RE.match(query):
        return match.group("name").strip(), None
    if match := _NEAR_PLACE_RE.match(query):
        return match.group("name").strip(), None
    return None


###############################################################################
def _names_centre_of(query: str) -> bool:
    """True for "downtown X", "centre of X" and "X city centre" forms."""

    return (
        _CENTRAL_SUFFIX_RE.match(query) is not None
        or _CENTRAL_PLACE_RE.match(query) is not None
        and not query.casefold().startswith(("central ", "the central "))
    )


###############################################################################
def _directional_part(location: ResolvedLocation, direction: str) -> ResolvedLocation:
    """Narrow an area to the half that its direction names."""

    if not location.bbox:
        return location
    west, south, east, north = location.bbox
    middle_latitude = (south + north) / 2
    middle_longitude = (west + east) / 2
    if direction.startswith("north"):
        south = middle_latitude
    elif direction.startswith("south"):
        north = middle_latitude
    elif direction.startswith("east"):
        west = middle_longitude
    else:
        east = middle_longitude
    return location.model_copy(
        update={
            "label": f"{direction.capitalize()} {location.label}",
            "latitude": (south + north) / 2,
            "longitude": (west + east) / 2,
            "bbox": [west, south, east, north],
            "location_type": "region",
        }
    )


###############################################################################
def _current_view_location(state: AgentRunState) -> ResolvedLocation | None:
    """The client-reported viewport as a bbox location, when one was sent."""

    view = json_object(state.map_memory.get("current_view"))
    if not view:
        return None
    try:
        current = ClientMapView.model_validate(
            {key: value for key, value in view.items() if key != "source"}
        )
    except ValidationError:
        return None
    return ResolvedLocation(
        label=CURRENT_VIEW_LABEL,
        latitude=current.center[1],
        longitude=current.center[0],
        source=CURRENT_VIEW_SOURCE,
        confidence=1.0,
        location_type="viewport",
        bbox=list(current.bounds),
        bbox_source=CURRENT_VIEW_SOURCE,
    )


###############################################################################
def _target_key(request: ResolveLocationInput) -> str:
    value = request.target_id or request.candidate_id or request.query or "location"
    return " ".join(value.casefold().split())


###############################################################################
def _normalized_phrase(value: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", value.casefold(), flags=re.UNICODE))


###############################################################################
def _retain_user_stated_location_components(query: str, user_message: str) -> str:
    """Drop model-added parent qualifiers that could conceal place ambiguity."""

    components = [part.strip() for part in query.split(",") if part.strip()]
    if len(components) < 2:
        return query

    message = f" {_normalized_phrase(user_message)} "
    target = _normalized_phrase(components[0])
    if not target or f" {target} " not in message:
        return query

    retained = [components[0]]
    for component in components[1:]:
        qualifier = _normalized_phrase(component)
        if qualifier and f" {qualifier} " in message:
            retained.append(component)
    return ", ".join(retained)


###############################################################################
def _search_text_coordinates(text: str) -> re.Match[str] | None:
    """Find a coordinate pair in free text, excluding dates and date ranges."""

    labeled = [
        match
        for match in LABELED_COORDINATE_PAIR_RE.finditer(text)
        if coordinate_values(match.group(0)) is not None
    ]
    if labeled:
        # Do not substitute the first point for another target in a comparison.
        return labeled[0] if len(labeled) == 1 else None
    # Same length as the input, so match positions stay valid.
    text = text.translate(MINUS_SIGNS)
    hemisphere = [
        match
        for match in HEMISPHERE_PAIR_RE.finditer(text)
        if hemisphere_pair_values(match.group(0)) is not None
    ]
    if hemisphere:
        return hemisphere[0] if len(hemisphere) == 1 else None
    for match in _COORDINATE_PAIR_SEARCH_RE.finditer(text):
        if _MONTH_BEFORE_RE.search(text[: match.start()]) is None:
            return match
    return None


###############################################################################
def _coordinates_from_match(match: re.Match[str] | None) -> tuple[float, float] | None:
    if match is None:
        return None
    if match.re in (LABELED_COORDINATE_PAIR_RE, HEMISPHERE_PAIR_RE):
        return parse_coordinate_pair(match.group(0))
    latitude = float(match.group("latitude"))
    longitude = float(match.group("longitude"))
    latitude_hemisphere = (match.group("latitude_hemisphere") or "").casefold()
    longitude_hemisphere = (match.group("longitude_hemisphere") or "").casefold()
    if latitude_hemisphere == "s":
        latitude = -abs(latitude)
    elif latitude_hemisphere == "n":
        latitude = abs(latitude)
    if longitude_hemisphere == "w":
        longitude = -abs(longitude)
    elif longitude_hemisphere == "e":
        longitude = abs(longitude)
    if not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
        return None
    return latitude, longitude


###############################################################################
def _memory_snapshot(state: AgentRunState) -> dict[str, object]:
    location: ResolvedLocation | None = None
    if state.active_map_session is not None:
        location = state.active_map_session.resolved_location
    if location is None and state.location_refs:
        location = next(iter(state.location_refs.values()))
    return {"active_location": location.model_dump(mode="json") if location else None}


###############################################################################
def _success(
    *, location: ResolvedLocation, target_key: str, started: float
) -> ToolResult:
    place = location.reverse_geocoded_name()
    return ToolResult(
        call_id="handler-call",
        tool_name="resolve_geospatial_location",
        status="success",
        summary=f"Resolved {location.label}" + (f": {place}." if place else "."),
        data={
            "target_id": target_key,
            "label": location.label,
            **({"place": place} if place else {}),
            "latitude": location.latitude,
            "longitude": location.longitude,
            "location_type": location.location_type,
            "bbox": location.bbox,
            "confidence": location.confidence,
        },
        semantic_outcome="resolved",
        metadata=ToolExecutionMetadata(
            duration_ms=max(0, int((time.perf_counter() - started) * 1000))
        ),
    )


###############################################################################
def _failure(
    *,
    code: str,
    message: str,
    recovery: str,
    started: float,
    semantic_outcome: str = "not_found",
    data: dict[str, object] | None = None,
) -> ToolResult:
    return ToolResult(
        call_id="handler-call",
        tool_name="resolve_geospatial_location",
        status="failed",
        summary=message,
        semantic_outcome=semantic_outcome,  # type: ignore[arg-type]
        data=data,
        error=ToolExecutionError(
            error_type="state_conflict",
            code=code,
            message=message,
            retryable=False,
            recovery=recovery,  # type: ignore[arg-type]
        ),
        metadata=ToolExecutionMetadata(
            duration_ms=max(0, int((time.perf_counter() - started) * 1000))
        ),
    )


__all__ = ["LocationToolHandler"]

"""Deterministic validation of the model-owned capability route."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from server.common.identifiers import (
    LABELED_COORDINATE_PAIR_RE,
    coordinate_values,
    mentions_coordinates,
    normalize_target_key,
    parse_coordinate_pair,
)
from server.contracts.geospatial import MapSession
from server.domain.agent.capability_domains import CapabilityDomain
from server.domain.agent.capability_route import (
    AgentRunState,
    AgentSpatialScope,
    AgentTemporalScope,
    CapabilityRoute,
    CapabilityRouteDecision,
    ConversationTask,
    GeometryOperationKind,
    RouteObligation,
    names_data_subject,
    places_named_in,
    same_target,
)
from server.domain.agent.task_ledger import (
    DEFAULT_FRESHNESS_SECONDS,
    same_variable,
    same_window,
)
from server.domain.agent.conversation import INFRASTRUCTURE_CLARIFICATION_OPTIONS
from server.domain.agent.decision import ResolvedLocation
from server.domain.agent.map_plan import (
    MARK_LOCATIONS_OPERATION,
    PLACE_MARKERS_INSTANCE_ID,
    canonical_mark_operation,
    is_mark_locations_operation,
)
from server.prompts.capability_route import ROUTE_EXAMPLE_QUERIES, ROUTE_EXAMPLE_TARGETS
from server.services.geospatial.capability_registry import CapabilityRegistry
from server.services.agent.basemap_intent import (
    CENTRE_TERMS,
    basemap_label,
    match_requested_basemap,
    names_basemap_style,
    names_centre,
    names_current_view,
    refers_to_basemap,
    refers_to_layer,
)
from server.services.agent.policy_engine import (
    is_text_location_lookup,
    route_allows_capability_execution,
)
from server.services.agent.tool_registry import is_active_map_update
from server.services.geospatial.runtime_registry import RuntimeRegistry

###############################################################################
_LOCATION_MAP_DISPLAY_TERMS = frozenset(
    {
        "show",
        "display",
        "view",
        "locate",
        "map",
        "put",
        "place",
        "landmark",
        "go",
        "take",
        "move",
        "bring",
        "navigate",
        "look",
        "mostrami",
        "portami",
        "montre",
        "montrez",
        "mappa",
    }
)
_LOCATION_MAP_DATA_TERMS = frozenset(
    {
        "find",
        "search",
        "near",
        "nearby",
        "within",
        "around",
        "poi",
        "amenity",
        "amenities",
        "cafe",
        "cafes",
        "clinic",
        "clinics",
        "hospital",
        "hospitals",
        "museum",
        "museums",
        "monument",
        "monuments",
        "temple",
        "temples",
        "cathedral",
        "cathedrals",
        "church",
        "churches",
        "castle",
        "castles",
        "palace",
        "palaces",
        "pharmacy",
        "pharmacies",
        "attraction",
        "attractions",
        "station",
        "stations",
        "data",
        "points",
        "most",
        "highest",
        "hottest",
        "wettest",
        "rain",
        "temperature",
        "seismic",
        "earthquake",
        "hotspot",
    }
)
# Narrower than _LOCATION_MAP_DATA_TERMS: a named landmark ("Cologne
# Cathedral") is still a place to display, not a data request.
_LOCATION_ONLY_EXCLUDED_TERMS = frozenset(
    {
        "find",
        "search",
        "near",
        "nearby",
        "within",
        "around",
        "poi",
        "amenity",
        "amenities",
        "cafe",
        "cafes",
        "hospital",
        "hospitals",
        "station",
        "stations",
        "data",
        "points",
    }
)
_PLACE_SEARCH_DATA_TERMS = frozenset(
    {
        "amenity",
        "amenities",
        "cafe",
        "cafes",
        "clinic",
        "clinics",
        "hospital",
        "hospitals",
        "museum",
        "museums",
        "pharmacy",
        "pharmacies",
        "poi",
        "station",
        "stations",
    }
)

# Also inside a tool's id ("location_to_coordinates").
_COORDINATES_WORD = re.compile(r"(?<![a-z])coordinates(?![a-z])", re.IGNORECASE)
# Capability-query words that describe the place or the map, never a dataset.
_PRESENTATION_QUERY_WORDS = frozenset(
    {
        "location",
        "locations",
        "details",
        "detail",
        "info",
        "information",
        "lookup",
        "position",
        "coordinates",
        "coordinate",
        "place",
        "map",
        "maps",
        "view",
        "basemap",
        "marker",
        "point",
        "pin",
        "landmark",
        "of",
        "the",
        "on",
    }
)
# Commercial map styles users name; the catalog serves its own basemap instead.
_UNSUPPORTED_STYLE_WORDS = frozenset({"google", "bing", "mapbox", "apple", "yandex"})
_INLINE_COORDINATE_PAIR = re.compile(
    r"(?<![\w.])[+-]?\d{1,2}\.\d+\s*,\s*[+-]?\d{1,3}\.\d+(?![\w.])"
)
# A negated presentation instruction ("do not add data layers", "without any
# overlays") excludes content; its nouns must not make the request data-bearing.
# Only inclusion verbs and layer nouns are negated here: "cities with no rain"
# still asks for rain data.
_NEGATED_PRESENTATION_CLAUSE = re.compile(
    r"\b(?:(?:do|does|should|must)\s+not|don['’]t|doesn['’]t|never|no\s+need\s+to)"
    r"\s+(?:add|show|include|display|overlay|draw|load|fetch|retrieve|use)\b[^.,;:!?]*"
    r"|\bwithout\s+(?:adding|showing|including|displaying|loading|any|extra|other|additional"
    r"|data|layers?|overlays?)\b[^.,;:!?]*"
    r"|\bno\s+(?:additional|extra|other|further)?\s*(?:data\s+)?(?:layers?|overlays?)\b",
    re.IGNORECASE,
)


###############################################################################
def affirmative_request_text(user_message: str) -> str:
    """Drop negated presentation instructions before vocabulary checks."""

    return _NEGATED_PRESENTATION_CLAUSE.sub(" ", user_message)


_REMOVAL_CLAUSE = re.compile(
    r"\b(?:remove|hide|delete|clear|drop|(?:turn|switch)\s+off|get\s+rid\s+of)\b"
    r"(?:(?!\band\b|\bthen\b)[^.,;:!?])*",
    re.IGNORECASE,
)


###############################################################################
def _affirmative_terms(user_message: str) -> set[str]:
    return set(
        re.findall(r"[a-z0-9]+", affirmative_request_text(user_message).casefold())
    )


# Fast routing accepts one display verb and one target, nothing else: a
# wrong deterministic route costs more than the routing call it saves.
_FAST_ROUTE_PATTERN = re.compile(
    r"^(?:please\s+)?(?:show|display|locate|map)(?:\s+me)?\s+(?:the\s+)?(?P<target>.+?)"
    r"(?:\s+on\s+(?:the\s+|a\s+)?map)?"
    r"(?P<coordinate_output>\s+and\s+(?:give|return|include)\s+(?:its\s+)?"
    r"(?:(?:decimal\s+)?coordinates|latitude\s+and\s+longitude(?:\s+in\s+decimal\s+degrees)?))?"
    r"\s*[.!]?$",
    re.IGNORECASE,
)
_FAST_ROUTE_COORDINATES = re.compile(
    r"^(?P<lat>[+-]?\d{1,2}(?:\.\d+)?)\s*,\s*(?P<lon>[+-]?\d{1,3}(?:\.\d+)?)$"
)
_FAST_ROUTE_PLACE = re.compile(r"^[^\W\d_]+(?:(?:\s+|['’.-]\s*)[^\W\d_]+)*\.?$")
_FAST_ROUTE_MAX_PLACE_TOKENS = 5
_FAST_ROUTE_EXCLUDED_TERMS = _LOCATION_MAP_DATA_TERMS | frozenset(
    {
        # Compound, comparative or relational requests.
        "and",
        "or",
        "then",
        "also",
        "plus",
        "with",
        "without",
        "vs",
        "versus",
        "compare",
        "between",
        "from",
        "to",
        "in",
        "on",
        "at",
        "over",
        "for",
        "by",
        "via",
        "into",
        "all",
        "every",
        "each",
        # References to conversation or map state.
        "it",
        "its",
        "there",
        "that",
        "this",
        "these",
        "those",
        "here",
        "them",
        "my",
        "our",
        "your",
        "same",
        "again",
        "previous",
        "last",
        # Map operations and data words outside the catalog vocabulary.
        "zoom",
        "pan",
        "layer",
        "layers",
        "basemap",
        "style",
        "route",
        "routes",
        "directions",
        "distance",
        "far",
        "nearest",
        "closest",
        "weather",
        "forecast",
        "rainfall",
        "snow",
        "wind",
        "flight",
        "flights",
        "ship",
        "ships",
        "volcano",
        "volcanoes",
        "wildfire",
        "wildfires",
        "fire",
        "fires",
        "flood",
        "floods",
    }
)


###############################################################################
def build_location_map_route(target_refs: list[str] | None = None) -> CapabilityRoute:
    return CapabilityRoute(
        primary_domain=CapabilityDomain.PLACE_SEARCH,
        secondary_domains=[CapabilityDomain.MAP_RENDERING],
        task_mode="execute",
        presentation="map",
        location_mode="target",
        capability_queries=["place search", "map viewport"],
        operation="show_location_on_map",
        target_refs=list(target_refs or []),
    )


###############################################################################
def build_location_map_fallback_route(user_message: str) -> CapabilityRoute | None:
    """Build a bounded map route when route bootstrap misses a plain place request."""

    terms = _affirmative_terms(user_message)
    if not terms.intersection(_LOCATION_MAP_DISPLAY_TERMS):
        return None
    if terms.intersection(_LOCATION_MAP_DATA_TERMS):
        return None
    return build_location_map_route(_stated_coordinate_pairs(user_message))


###############################################################################
def is_location_only_map_request(
    user_message: str,
    route: CapabilityRoute,
    *,
    requests_entities: bool = False,
) -> bool:
    """Keep named-place display separate from provider-data retrieval."""

    if (
        requests_entities
        or route.presentation not in {"map", "both"}
        or route.primary_domain is not CapabilityDomain.PLACE_SEARCH
    ):
        return False
    terms = _affirmative_terms(user_message)
    if not terms.intersection({"show", "display", "view", "locate", "map", "landmark"}):
        return False
    return not terms.intersection(_LOCATION_ONLY_EXCLUDED_TERMS)


###############################################################################
def _fast_route_target(user_message: str) -> tuple[str, bool] | None:
    match = _FAST_ROUTE_PATTERN.match(" ".join(user_message.split()))
    if match is None:
        return None
    target = match.group("target").strip()
    coordinate_output = bool(match["coordinate_output"])
    coordinates = _FAST_ROUTE_COORDINATES.match(target)
    if coordinates is not None:
        latitude, longitude = float(coordinates["lat"]), float(coordinates["lon"])
        return (
            (target, coordinate_output)
            if abs(latitude) <= 90 and abs(longitude) <= 180
            else None
        )
    components = (
        re.split(r"\s+in\s+", target, maxsplit=1, flags=re.IGNORECASE)
        if coordinate_output
        else [target]
    )
    if any(_FAST_ROUTE_PLACE.fullmatch(component) is None for component in components):
        return None
    target = ", ".join(components)
    tokens = re.findall(r"[^\W\d_]+", target.casefold())
    if not tokens or len(tokens) > _FAST_ROUTE_MAX_PLACE_TOKENS:
        return None
    if _FAST_ROUTE_EXCLUDED_TERMS.intersection(tokens) or names_centre(target):
        return None
    return target, coordinate_output


###############################################################################
def _fast_target_identity(target: str) -> str:
    """Treat 'Colosseum in Rome' and 'Colosseum, Rome' as the same target."""

    return normalize_target_key(re.sub(r"\s+in\s+", ", ", target, flags=re.IGNORECASE))


###############################################################################
def build_conversation_fallback_route() -> CapabilityRoute:
    """Build a text-only answer route when the model replied in plain text."""

    return CapabilityRoute(
        primary_domain=CapabilityDomain.CONVERSATION,
        task_mode="answer",
        presentation="text",
        location_mode="none",
    )


###############################################################################
class CapabilityRouter:
    # -------------------------------------------------------------------------
    def __init__(
        self,
        *,
        capability_registry: CapabilityRegistry,
        runtime_registry: RuntimeRegistry,
    ) -> None:
        self.capability_registry = capability_registry
        self.runtime_registry = runtime_registry

    # -------------------------------------------------------------------------
    def fast_route(self, user_message: str) -> CapabilityRoute | None:
        """Route an unequivocal single-place display request without a model call.

        Accepts one display verb plus one named place or coordinate pair.
        Anything compound, relational, referential or naming catalog content
        returns None, so the caller falls back to model routing.
        """

        match = _fast_route_target(user_message)
        if match is None:
            return None
        target, coordinate_output = match
        if not _FAST_ROUTE_COORDINATES.match(target):
            # A catalog word ("airports", "webcams") names a layer, not a place.
            if self.capability_registry.mentions_capability(target):
                return None
        route = build_location_map_route([target])
        if coordinate_output:
            return route.model_copy(
                update={
                    "presentation": "both",
                    "primary_domain": CapabilityDomain.MAP_RENDERING,
                    "secondary_domains": [],
                }
            )
        return route

    # -------------------------------------------------------------------------
    def requests_catalog_entities(self, user_message: str) -> bool:
        """Whether the message asks for provider records, not only a viewport.

        This one predicate keeps routing, location-only map recovery and the
        completion contract consistent instead of each keeping a vocabulary.
        """

        text = affirmative_request_text(user_message)
        if _INLINE_COORDINATE_PAIR.search(text) or LABELED_COORDINATE_PAIR_RE.search(
            text
        ):
            # "Use the coordinates as given" names the stated pair, not the
            # catalog's coordinate records.
            text = _COORDINATES_WORD.sub(" ", text)
        return self.capability_registry.requests_catalog_entities(text)

    # -------------------------------------------------------------------------
    def _normalize_presentation_query_route(
        self, route: CapabilityRoute, *, user_message: str
    ) -> tuple[CapabilityRoute, str | None]:
        """Treat queries that name no dataset as presentation, not data.

        "Show this point on the OpenStreetMap basemap" names the map style, and
        a query "colosseum" for target "Colosseum, Rome" repeats the place. A
        route whose queries are only such words is a location-only map, so it
        never owes provider evidence.
        """

        if (
            route.task_mode != "execute"
            or route.presentation not in {"map", "both"}
            or route.primary_domain is CapabilityDomain.MAP_STATE
            or route.analysis is not None
            or not route.target_refs
            or not route.capability_queries
            or self.requests_catalog_entities(user_message)
        ):
            return route, None
        if (
            route.temporal_scope != AgentTemporalScope()
            or (route.spatial_scope is not None and route.spatial_scope.kind != "point")
            or _affirmative_terms(user_message).intersection(_PLACE_SEARCH_DATA_TERMS)
        ):
            return route, None
        basemaps = self.capability_registry.list_basemaps()
        # The user, not only the route model, must name the map style.
        styled = bool(basemaps) and names_basemap_style(user_message, basemaps)
        names_entry = self.capability_registry.names_catalog_entry
        location_queries = {"place search", "map viewport", "geocoding"}
        queries = [str(query).strip().casefold() for query in route.capability_queries]
        target_words = {
            word
            for ref in route.target_refs
            for word in normalize_target_key(ref).split()
        }

        def basemap_query(query: str) -> bool:
            return (
                styled and refers_to_basemap(query, basemaps) and not names_entry(query)
            )

        style_words = _UNSUPPORTED_STYLE_WORDS | {
            word
            for item in basemaps
            for word in normalize_target_key(basemap_label(item)).split()
        }

        def target_echo(query: str) -> bool:
            # "colosseum location details" for target "Colosseum, Rome" or
            # "openstreetmap map view" repeat the place or name the map; the
            # rest must name no dataset the catalog knows.
            words = set(normalize_target_key(query).split())
            residual = words - _PRESENTATION_QUERY_WORDS - style_words
            return (
                bool(words)
                and residual <= target_words
                and not (
                    residual
                    and self.capability_registry.mentions_capability(" ".join(residual))
                )
            )

        presentation_queries = [
            query for query in queries if basemap_query(query) or target_echo(query)
        ]
        # Data obligations come from the user's words: where the message asks
        # only where one named place is and names no dataset beside it, the
        # model's query wording does not create one.
        message_names_data = any(
            self.capability_registry.mentions_capability(word)
            for word in _affirmative_terms(user_message)
            - _PRESENTATION_QUERY_WORDS
            - target_words
        )
        position_only = _asks_named_place_position(route, user_message) and not (
            message_names_data
        )
        if not position_only and (
            not presentation_queries
            or not all(
                query in location_queries or query in presentation_queries
                for query in queries
            )
        ):
            return route, None
        operation = (
            MARK_LOCATIONS_OPERATION
            if is_mark_locations_operation(route.operation)
            or _asks_for_marker(user_message)
            else "show_location_on_map"
        )
        return (
            route.model_copy(
                update={
                    "primary_domain": CapabilityDomain.MAP_RENDERING,
                    "secondary_domains": [],
                    "capability_queries": ["place search", "map viewport"],
                    "operation": operation,
                    "spatial_scope": None,
                    "filters": {},
                    "target_requirements": [],
                }
            ),
            "presentation_query_route_normalized",
        )

    # -------------------------------------------------------------------------
    def _normalize_catalog_reference_targets(
        self, route: CapabilityRoute
    ) -> tuple[CapabilityRoute, str | None]:
        """Move catalog layer, product and dataset names out of the place targets.

        A name the catalog knows ("Surface Temperature Day", a layer id) is a
        capability reference, never a place to geocode; it becomes a
        capability query so discovery can match it.
        """

        names_entry = self.capability_registry.names_catalog_entry
        if (
            route.task_mode != "execute"
            or route.primary_domain is CapabilityDomain.MAP_STATE
            or route.operation == "discover_available_map_data"
        ):
            return route, None
        references = [ref for ref in route.target_refs if names_entry(ref)]
        if not references:
            return route, None
        queries = list(route.capability_queries)
        known = {query.casefold() for query in queries}
        queries.extend(ref for ref in references if ref.casefold() not in known)
        spatial = route.spatial_scope
        if spatial is not None:
            kept = [ref for ref in spatial.target_refs if ref not in references]
            spatial = spatial.model_copy(update={"target_refs": kept}) if kept else None
        secondary = list(route.secondary_domains)
        primary = route.primary_domain
        if primary is CapabilityDomain.PLACE_SEARCH:
            primary = CapabilityDomain.DATA_RETRIEVAL
            if route.presentation in {"map", "both"}:
                secondary = [CapabilityDomain.MAP_RENDERING]
        elif CapabilityDomain.PLACE_SEARCH in secondary:
            secondary.remove(CapabilityDomain.PLACE_SEARCH)
        if (
            CapabilityDomain.DATA_RETRIEVAL in secondary
            and primary is CapabilityDomain.DATA_RETRIEVAL
        ):
            secondary.remove(CapabilityDomain.DATA_RETRIEVAL)
        return (
            route.model_copy(
                update={
                    "primary_domain": primary,
                    "secondary_domains": secondary,
                    "target_refs": [
                        r for r in route.target_refs if r not in references
                    ],
                    "spatial_scope": spatial,
                    "capability_queries": queries,
                }
            ),
            "catalog_reference_not_a_place",
        )

    # -------------------------------------------------------------------------
    def validate_route(
        self,
        proposed: CapabilityRoute,
        *,
        user_message: str,
        active_state: AgentRunState,
    ) -> CapabilityRouteDecision:
        """Validate route semantics and return only an eligible shortlist."""

        decision = self._validate_route(
            proposed, user_message=user_message, active_state=active_state
        )
        reconciled = _reconcile_declared_obligations(proposed, decision.route)
        if reconciled is decision.route:
            return decision
        return decision.model_copy(update={"route": reconciled})

    # -------------------------------------------------------------------------
    def _validate_route(
        self,
        proposed: CapabilityRoute,
        *,
        user_message: str,
        active_state: AgentRunState,
    ) -> CapabilityRouteDecision:
        reasons: list[str] = []
        rejected: list[str] = []
        valid_explicit_ids: list[str] = []
        if _copies_route_example(proposed, user_message):
            return CapabilityRouteDecision(
                status="rejected",
                route=proposed,
                rejected_capability_ids=[],
                reason_codes=[ROUTE_COPIED_EXAMPLE],
            )
        proposed, semantic_reason = _normalize_route_semantics(proposed)
        if semantic_reason is not None:
            reasons.append(semantic_reason)
        proposed, unsupported_reason = _answer_unsupported_map_state_route(proposed)
        if unsupported_reason is not None:
            reasons.append(unsupported_reason)
        proposed, reference_reason = self._normalize_catalog_reference_targets(proposed)
        if reference_reason is not None:
            reasons.append(reference_reason)
        proposed, coordinate_target_reason = _ground_stated_coordinates(
            proposed, user_message=user_message
        )
        if coordinate_target_reason is not None:
            reasons.append(coordinate_target_reason)
        proposed, join_distance_reason = _separate_join_distance(
            proposed, user_message=user_message
        )
        if join_distance_reason is not None:
            reasons.append(join_distance_reason)
        proposed, basemap_reason = self._normalize_presentation_query_route(
            proposed, user_message=user_message
        )
        if basemap_reason is not None:
            reasons.append(basemap_reason)
        proposed, discovery_reason = _normalize_capability_inventory_route(
            proposed, user_message=user_message
        )
        if discovery_reason is not None:
            reasons.append(discovery_reason)
        proposed, evidence_reason = _normalize_text_evidence_inspection_route(
            proposed, user_message=user_message, active_state=active_state
        )
        if evidence_reason is not None:
            reasons.append(evidence_reason)
        proposed, coordinate_reason = _normalize_text_only_coordinate_route(
            proposed, user_message=user_message
        )
        if coordinate_reason is not None:
            reasons.append(coordinate_reason)
        # The catalog's coordinate tool makes "coordinates" a data noun, but a
        # normalized lookup asks for the place's position, not provider records.
        requests_entities = self.requests_catalog_entities(
            _COORDINATES_WORD.sub(" ", user_message)
            if coordinate_reason is not None
            else user_message
        )
        if (
            proposed.operation == "show_location_on_map"
            and (simple_display := _fast_route_target(user_message)) is not None
            and simple_display[1]
            and [_fast_target_identity(ref) for ref in proposed.target_refs]
            == [_fast_target_identity(simple_display[0])]
        ):
            # The exact fast syntax asks for the resolved position, not the
            # catalog's coordinate lookup tool as separate provider data.
            requests_entities = False
        proposed, map_data_reason = _normalize_data_bearing_map_route(
            proposed, user_message=user_message, requests_entities=requests_entities
        )
        if map_data_reason is not None:
            reasons.append(map_data_reason)
        proposed, analysis_reason = _normalize_metadata_only_analysis_route(proposed)
        if analysis_reason is not None:
            reasons.append(analysis_reason)
        proposed, filter_time_reason = _lift_temporal_filters(proposed)
        if filter_time_reason is None:
            proposed, filter_time_reason = _apply_message_period(proposed, user_message)
        if filter_time_reason == TEMPORAL_FILTER_UNPARSEABLE:
            return CapabilityRouteDecision(
                status="rejected",
                route=proposed,
                rejected_capability_ids=[],
                reason_codes=[*dict.fromkeys([*reasons, filter_time_reason])],
            )
        if filter_time_reason is not None:
            reasons.append(filter_time_reason)
        proposed, temporal_reason = _normalize_recent_scope(proposed)
        if temporal_reason is not None:
            reasons.append(temporal_reason)
        proposed, location_map_reason = _normalize_location_map_route(
            proposed, user_message=user_message, requests_entities=requests_entities
        )
        if location_map_reason is not None:
            reasons.append(location_map_reason)
        proposed, marker_reason = _ground_marker_request(
            proposed,
            user_message=user_message,
            active_session=active_state.active_map_session,
        )
        if marker_reason is not None:
            reasons.append(marker_reason)
        if (
            is_mark_locations_operation(proposed.operation)
            and proposed.task_mode == "execute"
        ):
            if not proposed.target_refs:
                return CapabilityRouteDecision(
                    status="clarification",
                    route=proposed,
                    rejected_capability_ids=[],
                    reason_codes=[*dict.fromkeys([*reasons, "mark_targets_missing"])],
                    clarification_question="Which places should I mark on the map?",
                )
            # Marking pins each named place on the map: a location-only
            # presentation whose places are resolved, never a provider query.
            proposed = proposed.model_copy(
                update={
                    "primary_domain": CapabilityDomain.MAP_RENDERING,
                    "secondary_domains": [],
                    "presentation": "map",
                    "location_mode": "target",
                    "capability_queries": ["place search", "map viewport"],
                    "analysis": None,
                    "spatial_scope": None,
                    "target_requirements": [],
                }
            )
            reasons.append("mark_locations_route_normalized")
        if (
            proposed.task_mode == "execute"
            and proposed.operation == "inspect_evidence"
            and not active_state.evidence_refs
        ):
            return CapabilityRouteDecision(
                status="clarification",
                route=proposed,
                rejected_capability_ids=rejected,
                reason_codes=[*dict.fromkeys([*reasons, "no_evidence_to_inspect"])],
                clarification_question=(
                    "There are no earlier results in this conversation to look at. "
                    "Which data should I retrieve first?"
                ),
            )
        contract_reasons = _route_contract_reason_codes(proposed)
        if contract_reasons:
            return CapabilityRouteDecision(
                status="rejected",
                route=proposed,
                rejected_capability_ids=[],
                reason_codes=list(dict.fromkeys([*reasons, *contract_reasons])),
            )
        if proposed.primary_domain is not CapabilityDomain.MAP_STATE:
            # A target that only repeats the requested data is not a place; a
            # global request then falls back to World below.
            subject_refs = [
                ref for ref in proposed.target_refs if names_data_subject(ref, proposed)
            ]
            if subject_refs:
                proposed = proposed.model_copy(
                    update={
                        "target_refs": [
                            r for r in proposed.target_refs if r not in subject_refs
                        ],
                        "target_requirements": [
                            r
                            for r in proposed.target_requirements
                            if r.target_ref not in subject_refs
                        ],
                    }
                )
                reasons.append("data_subject_not_a_place")
        active_map_update = is_active_map_update(proposed, active_state)
        if active_map_update and proposed.presentation == "text":
            # Mutating a displayed map requires the browser handshake even
            # when the route model asks for only a textual confirmation.
            proposed = proposed.model_copy(update={"presentation": "both"})
            reasons.append("active_map_update_requires_render")
        if active_map_update and proposed.location_mode != "none":
            proposed = proposed.model_copy(update={"location_mode": "none"})
            reasons.append("active_map_update_uses_current_map")
        for capability_id in proposed.explicit_capability_ids:
            normalized_id = capability_id.strip()
            capability = self.capability_registry.get_capability(normalized_id)
            if capability is None:
                rejected.append(normalized_id)
                reasons.append("unknown_capability_id")
                continue
            if not self.runtime_registry.is_enabled(normalized_id):
                rejected.append(normalized_id)
                reasons.append("capability_disabled")
                continue
            if not self.runtime_registry.access_available(normalized_id):
                rejected.append(normalized_id)
                reasons.append("capability_unavailable")
                continue
            valid_explicit_ids.append(normalized_id)

        if proposed.task_mode == "execute" and (
            _is_broad_infrastructure_route(proposed)
            or _is_ambiguous_infrastructure_message(user_message)
        ):
            return CapabilityRouteDecision(
                status="clarification",
                route=proposed,
                rejected_capability_ids=rejected,
                reason_codes=[
                    *dict.fromkeys([*reasons, "ambiguous_infrastructure_category"])
                ],
                clarification_question=(
                    "Which infrastructure category do you need: EV charging stations, "
                    "buildings, airports, roads/transit, or another specific category?"
                ),
                clarification_options=list(INFRASTRUCTURE_CLARIFICATION_OPTIONS),
            )

        # A new map cannot be prepared without a validated location.  Keep this
        # prerequisite server-owned so a model route that asks for a map but
        # forgets it still enters the typed location tool phase.
        if (
            proposed.task_mode == "execute"
            and proposed.presentation in {"map", "both"}
            and active_state.active_map_session is None
            and proposed.location_mode == "none"
        ):
            proposed = proposed.model_copy(
                update={
                    "location_mode": "search_area" if proposed.analysis else "target"
                }
            )
            reasons.append("location_required_for_new_map")
        if (
            proposed.task_mode == "execute"
            and (proposed.target_refs or proposed.spatial_scope is not None)
            and proposed.location_mode == "none"
            and not active_map_update
        ):
            proposed = proposed.model_copy(update={"location_mode": "target"})
            reasons.append("location_required_for_semantic_scope")

        if (
            proposed.analysis is not None
            and proposed.location_mode == "target"
            and (
                proposed.spatial_scope is None
                or proposed.spatial_scope.relationship
                not in {"near", "around", "within_distance"}
            )
        ):
            proposed = proposed.model_copy(update={"location_mode": "search_area"})
        if proposed.location_mode == "search_area":
            refs = (
                proposed.target_refs
                or (
                    proposed.spatial_scope.target_refs if proposed.spatial_scope else []
                )
                or ["World"]
            )
            proposed = proposed.model_copy(
                update={
                    "target_refs": refs,
                    "spatial_scope": proposed.spatial_scope
                    or AgentSpatialScope(
                        kind="bbox", relationship="in", target_refs=refs
                    ),
                }
            )

        named_steps = _geometry_steps(proposed.operation)
        if (
            proposed.requires_geometry
            and named_steps
            and not proposed.geometry_operations
        ):
            # A compound operation name ("buffer_and_clip") states the steps in
            # order; keep them as the geometry contract instead of discarding them.
            proposed = proposed.model_copy(update={"geometry_operations": named_steps})
        if (
            proposed.analysis is not None or proposed.requires_geometry
        ) and proposed.operation != "inspect_evidence":
            # Analysis and geometry derivation (area, buffer, join, overlay) are
            # performed by transform_evidence, never by inventing a provider
            # operation such as rank_precipitation, measure_area or buffer_and_clip.
            # Ranking results already retrieved stays an evidence inspection.
            proposed = proposed.model_copy(
                update={
                    "operation": "show"
                    if proposed.presentation in {"map", "both"}
                    else "inspect"
                }
            )

        route_domains = {proposed.primary_domain, *proposed.secondary_domains}
        basemaps = (
            self.capability_registry.list_basemaps()
            if proposed.primary_domain is CapabilityDomain.MAP_STATE
            else []
        )
        places = [
            ref
            for ref in proposed.target_refs
            if not refers_to_basemap(ref, basemaps) and not refers_to_layer(ref)
        ]
        if basemaps and active_state.active_map_session is None:
            # "Remove that layer and just show Tokyo" after an earlier turn
            # resolved Tokyo: a place the message names again is the new map's
            # target, and a model target the message never mentions (the
            # removed layer's subject, "weather radar") is not a place.
            named = [
                name
                for _, name in places_named_in(user_message, active_state.location_refs)
            ]
            if named:
                message_words = set(normalize_target_key(user_message).split())
                places = list(
                    dict.fromkeys(
                        [
                            *named,
                            *(
                                ref
                                for ref in places
                                if set(normalize_target_key(ref).split())
                                <= message_words
                            ),
                        ]
                    )
                )
        if basemaps and active_state.active_map_session is None and places:
            # With no map yet, a named place makes this a new map (for example
            # the answer to "Which place should I show?"); the requested style
            # is applied when the map plan is built. A dataset the message asks
            # to overlay is still owed on it.
            names_entry = self.capability_registry.names_catalog_entry
            wanted = _REMOVAL_CLAUSE.sub(" ", affirmative_request_text(user_message))
            if names_entry(wanted):
                queries = list(proposed.capability_queries)
                if not any(names_entry(query) for query in queries):
                    queries.append(wanted.strip())
                update: dict[str, Any] = {
                    "primary_domain": CapabilityDomain.MAP_RENDERING,
                    "secondary_domains": [CapabilityDomain.DATA_RETRIEVAL],
                    "capability_queries": queries,
                    "operation": "add_layer",
                }
            else:
                update = {
                    "primary_domain": CapabilityDomain.PLACE_SEARCH,
                    "secondary_domains": [CapabilityDomain.MAP_RENDERING],
                    "capability_queries": ["place search", "map viewport"],
                    "operation": "show_location_on_map",
                }
            proposed = proposed.model_copy(
                update={
                    **update,
                    "presentation": "map",
                    "location_mode": "target",
                    "target_refs": places,
                }
            )
            route_domains = {proposed.primary_domain, *proposed.secondary_domains}
            reasons.append("map_state_without_map_becomes_new_map")
        if proposed.primary_domain is CapabilityDomain.MAP_STATE:
            if active_state.active_map_session is None:
                requested = match_requested_basemap(user_message, basemaps)
                style = next(
                    (
                        basemap_label(item)
                        for item in basemaps
                        if item.get("id") == requested
                    ),
                    None,
                )
                return CapabilityRouteDecision(
                    status="clarification",
                    route=proposed,
                    rejected_capability_ids=rejected,
                    reason_codes=[*dict.fromkeys([*reasons, "active_map_required"])],
                    clarification_question=(
                        "There is no map yet, so there is no layer to change. "
                        "Which place or data should I show first?"
                        if proposed.target_refs
                        and all(refers_to_layer(ref) for ref in proposed.target_refs)
                        else f"There is no map yet. Which place should I show with {style}?"
                        if style
                        else "There is no map yet. Which place should I show first?"
                    ),
                )
            refs = [
                ref
                for ref in proposed.target_refs
                if not refers_to_basemap(ref, basemaps)
                and not _is_view_anchor(ref, active_state.active_map_session)
            ]
            if refs != proposed.target_refs:
                # A basemap is a style of the active map and "the city centre" is
                # a spot on it: neither is a new place or layer.
                proposed = proposed.model_copy(
                    update={
                        "target_refs": refs,
                        "location_mode": "none",
                        "spatial_scope": proposed.spatial_scope if refs else None,
                    }
                )

        proposed = _prune_target_requirements(proposed)
        if proposed.task_mode == "clarify":
            if not proposed.clarification_question:
                return CapabilityRouteDecision(
                    status="rejected",
                    route=proposed,
                    rejected_capability_ids=rejected,
                    reason_codes=[
                        *dict.fromkeys([*reasons, "clarification_question_missing"])
                    ],
                )
            return CapabilityRouteDecision(
                status="clarification",
                route=proposed,
                rejected_capability_ids=rejected,
                reason_codes=[
                    *dict.fromkeys([*reasons, "model_requested_clarification"])
                ],
                clarification_question=proposed.clarification_question,
                clarification_options=list(proposed.clarification_options),
            )

        if proposed.clarification_question is not None:
            reasons.append("clarification_question_not_allowed")
        if proposed.clarification_options:
            # Answer choices belong to a clarification only; drop them quietly.
            proposed = proposed.model_copy(update={"clarification_options": []})

        catalog_discovery = proposed.operation == "discover_available_map_data"
        evidence_inspection_only = (
            proposed.operation == "inspect_evidence"
            and "text_evidence_inspection_route_normalized" in reasons
        )
        shortlist_inputs: dict[str, Any] = dict(
            domains=route_domains,
            queries=proposed.capability_queries,
            explicit_ids=valid_explicit_ids,
            runtime_registry=self.runtime_registry,
            limit=12,
            operation=proposed.operation,
            scope_kind=_concrete_scope_kind(proposed, active_state),
            temporal_mode=(
                proposed.temporal_scope.mode
                if proposed.temporal_scope.mode != "none"
                else None
            ),
            temporal_granularity=proposed.temporal_scope.granularity,
            has_explicit_time_range=any(
                value is not None
                for value in (
                    proposed.temporal_scope.reference_time_iso,
                    proposed.temporal_scope.start_time_iso,
                    proposed.temporal_scope.end_time_iso,
                )
            ),
            location=_single_known_location(active_state),
        )
        skip_shortlist = (
            catalog_discovery
            or evidence_inspection_only
            or bool(proposed.explicit_capability_ids and not valid_explicit_ids)
        )
        candidates = (
            []
            if skip_shortlist
            else self.capability_registry.shortlist(
                requires_render=proposed.presentation in {"map", "both"},
                **shortlist_inputs,
            )
        )
        if proposed.presentation == "both" and not skip_shortlist:
            # Text plus map is a preference: a source that cannot render still
            # answers the question. Prefer it only when it is a clearly better
            # subject match than every renderable candidate (or none exists).
            text_candidates = self.capability_registry.shortlist(
                requires_render=False, **shortlist_inputs
            )
            best_text = max(
                (float(item.get("routing_score") or 0.0) for item in text_candidates),
                default=None,
            )
            best_render = max(
                (float(item.get("routing_score") or 0.0) for item in candidates),
                default=None,
            )
            if best_text is not None and (
                best_render is None
                or best_text >= best_render + _TEXT_ONLY_SCORE_MARGIN
            ):
                proposed = proposed.model_copy(update={"presentation": "text"})
                candidates = text_candidates
                reasons.append("text_only_capability_preferred")
        capability_ids = [
            str(item.get("id") or "").strip()
            for item in candidates
            if (
                str(item.get("id") or "").strip()
                and _is_executable_candidate(item)
                and str(item.get("id") or "").strip()
                not in active_state.excluded_capability_ids
            )
        ]

        if (
            proposed.task_mode == "execute"
            and not capability_ids
            and _is_unsupported_boundary_route(proposed)
        ):
            reason_codes = [*reasons, "unsupported_boundary_scope"]
            if active_state.active_map_session is not None:
                reason_codes.append("active_map_preserved")
            return CapabilityRouteDecision(
                status="clarification",
                route=proposed,
                rejected_capability_ids=rejected,
                reason_codes=list(dict.fromkeys(reason_codes)),
                clarification_question=(
                    "The enabled catalog does not provide an exact administrative "
                    "boundary layer for this request, so I left the active map "
                    "unchanged. Would a generalized geographic-context boundary "
                    "or another supported regional layer work instead?"
                ),
            )

        if proposed.task_mode == "execute" and not capability_ids:
            if any(
                reason
                in {
                    "text_only_coordinate_lookup_route_normalized",
                    "text_evidence_inspection_route_normalized",
                }
                for reason in reasons
            ):
                return CapabilityRouteDecision(
                    status="accepted",
                    route=proposed,
                    rejected_capability_ids=rejected,
                    reason_codes=list(dict.fromkeys(reasons)),
                )
            status = (
                "discovery_required"
                if not proposed.explicit_capability_ids
                else "no_capability"
            )
            no_candidate_reason = (
                [
                    "discovery_required"
                    if status == "discovery_required"
                    else "no_eligible_capability",
                    "no_renderable_capability",
                ]
                if proposed.presentation in {"map", "both"}
                else [
                    "discovery_required"
                    if status == "discovery_required"
                    else "no_eligible_capability"
                ]
            )
            return CapabilityRouteDecision(
                status=status,  # type: ignore[arg-type]
                route=proposed,
                rejected_capability_ids=rejected,
                reason_codes=[
                    *dict.fromkeys(
                        [
                            *reasons,
                            *no_candidate_reason,
                        ]
                    )
                ],
            )

        status = (
            "rejected"
            if reasons and "clarification_question_not_allowed" in reasons
            else "accepted"
        )
        return CapabilityRouteDecision(
            status=status,
            route=proposed,
            capability_ids=capability_ids,
            rejected_capability_ids=rejected,
            reason_codes=list(dict.fromkeys(reasons)),
        )


###############################################################################
def _reconcile_declared_obligations(
    proposed: CapabilityRoute, validated: CapabilityRoute
) -> CapabilityRoute:
    """Drop declared parts that a deliberate server normalization replaced.

    Validation may remove a catalog name from the places, answer a map request
    in text, clear an analysis, or reduce marking to a location-only map; each
    such rule is recorded in the decision's reason codes.  The declared
    obligation that rule replaced is dropped here so the pre-tool consistency
    check only flags parts the routing model itself left out.
    """

    if not validated.obligations:
        return validated
    validated_places = {
        normalize_target_key(ref)
        for ref in [
            *validated.target_refs,
            *(validated.spatial_scope.target_refs if validated.spatial_scope else []),
        ]
    }
    removed_places = {
        normalize_target_key(ref)
        for ref in [
            *proposed.target_refs,
            *(proposed.spatial_scope.target_refs if proposed.spatial_scope else []),
        ]
    } - validated_places
    dropped_kinds: set[str] = set()
    if proposed.presentation != "text" and validated.presentation == "text":
        dropped_kinds.add("presentation")
    if validated.analysis is None and (
        proposed.analysis is not None or validated.target_area_km2 is not None
    ):
        # A requested view size is framing, carried by target_area_km2.
        dropped_kinds.add("analysis")
    if is_mark_locations_operation(validated.operation):
        dropped_kinds.update({"data", "analysis"})
    if (
        validated.operation == "show_location_on_map"
        and proposed.operation != "show_location_on_map"
    ):
        # The map style the user named is the data ("a shaded elevation map").
        dropped_kinds.add("data")
    if is_text_location_lookup(validated):
        # The resolved position is the whole deliverable of this route.
        dropped_kinds.update({"data", "analysis", "presentation"})
    kept: list[RouteObligation] = []
    for item in validated.obligations:
        if item.kind in dropped_kinds:
            continue
        if (
            item.kind == "identification"
            and item.target_refs
            and not any(
                parse_coordinate_pair(ref) is not None for ref in item.target_refs
            )
        ):
            # Only bare coordinates need naming; a named target already is one.
            continue
        if (
            validated.target_area_km2 is not None
            and item.kind == "data"
            and re.search(r"\bkm|\barea\b", item.variable or "", re.IGNORECASE)
        ):
            # The requested view size is framing, not data to retrieve.
            continue
        places = [
            ref
            for ref in item.target_refs
            if normalize_target_key(ref) not in removed_places
        ]
        if item.target_refs and not places:
            # Every place it named was a catalog reference, not a place.
            continue
        kept.append(item.model_copy(update={"target_refs": places}))
    if kept == validated.obligations:
        return validated
    return validated.model_copy(update={"obligations": kept})


###############################################################################
# One direct subject-identity match, the weight the registry gives a capability
# whose declared subject is the requested one (``capability_registry.shortlist``).
_TEXT_ONLY_SCORE_MARGIN = 120.0

_VIEW_ANCHOR_FILLER = frozenset({"the", "city", "of", "s", "town", "historic"})


def _is_view_anchor(ref: str, session: MapSession) -> bool:
    """Return whether a map-state target is the view or the centre already shown."""

    if names_current_view(ref):
        return True
    if not names_centre(ref):
        return False
    words = set(re.findall(r"\w+", ref.casefold()))
    place_words = set(re.findall(r"\w+", session.resolved_location.label.casefold()))
    return words - CENTRE_TERMS - _VIEW_ANCHOR_FILLER <= place_words


_GEOMETRY_STEP_WORDS: dict[str, GeometryOperationKind] = {
    "area": "area",
    "buffer": "buffer",
    "join": "spatial_join",
    "intersect": "intersection",
    "intersection": "intersection",
    "union": "union",
    "difference": "difference",
    "clip": "clip",
}


###############################################################################
def _geometry_steps(operation: str | None) -> list[GeometryOperationKind]:
    """Ordered geometry steps a compound operation name states ("buffer_and_clip")."""

    words = re.split(r"[^a-z]+", (operation or "").casefold())
    steps: list[GeometryOperationKind] = [
        _GEOMETRY_STEP_WORDS[word] for word in words if word in _GEOMETRY_STEP_WORDS
    ]
    return steps[:4]


###############################################################################
def _is_executable_candidate(capability: dict[str, object]) -> bool:
    """Keep renderer-only descriptors out of the generic provider tool."""

    kind = (
        str(capability.get("capabilityKind") or capability.get("capability_kind") or "")
        .strip()
        .casefold()
    )
    return kind != "basemap" and capability.get("runtime_render_ready") is not False


###############################################################################
def _route_contract_reason_codes(route: CapabilityRoute) -> list[str]:
    """Enforce the route contract before any capability discovery or execution."""

    if route.task_mode not in {"answer", "clarify"}:
        return []
    reasons: list[str] = []
    if route.primary_domain is not CapabilityDomain.CONVERSATION:
        reasons.append("route_task_mode_requires_conversation_domain")
    if route.secondary_domains:
        reasons.append("route_task_mode_disallows_secondary_domains")
    if route.location_mode != "none":
        reasons.append("route_task_mode_disallows_location_requirement")
    if route.analysis is not None:
        reasons.append("route_task_mode_disallows_analysis")
    if route.presentation != "text":
        reasons.append("route_task_mode_disallows_map_presentation")
    if route.capability_queries:
        reasons.append("route_task_mode_disallows_capability_queries")
    if route.explicit_capability_ids:
        reasons.append("route_task_mode_disallows_capability_ids")
    if route.operation:
        reasons.append("route_task_mode_disallows_operation")
    if route.target_refs:
        reasons.append("route_task_mode_disallows_target_refs")
    if route.spatial_scope is not None:
        reasons.append("route_task_mode_disallows_spatial_scope")
    if route.filters:
        reasons.append("route_task_mode_disallows_filters")
    if route.temporal_scope.mode != "none" or any(
        value is not None
        for value in (
            route.temporal_scope.reference_time_iso,
            route.temporal_scope.start_time_iso,
            route.temporal_scope.end_time_iso,
        )
    ):
        reasons.append("route_task_mode_disallows_temporal_scope")
    if route.clarification_question is not None and route.task_mode == "answer":
        reasons.append("answer_route_disallows_clarification_question")
    return reasons


###############################################################################
def _single_known_location(state: AgentRunState) -> ResolvedLocation | None:
    if len(state.location_refs) == 1:
        return next(iter(state.location_refs.values()))
    if state.active_map_session is not None:
        return state.active_map_session.resolved_location
    return None


###############################################################################
def _route_terms(route: CapabilityRoute) -> set[str]:
    values = [route.operation or "", *route.capability_queries]
    return {
        token
        for value in values
        for token in re.findall(r"[a-z0-9]+", str(value).casefold())
        if len(token) > 1
    }


###############################################################################
def _is_broad_infrastructure_route(route: CapabilityRoute) -> bool:
    terms = _route_terms(route)
    if "infrastructure" not in terms:
        return False
    specific_terms = terms.difference(
        {
            "and",
            "category",
            "categories",
            "data",
            "find",
            "get",
            "general",
            "infrastructure",
            "kind",
            "kinds",
            "layer",
            "map",
            "nearby",
            "of",
            "on",
            "retrieve",
            "show",
            "specific",
            "subtype",
            "subtypes",
            "the",
            "to",
            "type",
            "types",
        }
    )
    return not specific_terms


###############################################################################
def _is_ambiguous_infrastructure_message(user_message: str) -> bool:
    """Guard raw generic infrastructure wording before model subtype guesses."""

    terms = set(re.findall(r"[a-z0-9]+", user_message.casefold()))
    if "infrastructure" not in terms:
        return False
    subtype_terms = {
        "airport",
        "airports",
        "building",
        "buildings",
        "charging",
        "charger",
        "chargers",
        "ev",
        "electric",
        "electricity",
        "power",
        "road",
        "roads",
        "transit",
        "transport",
        "utility",
        "utilities",
    }
    return not terms.intersection(subtype_terms)


###############################################################################
def _is_unsupported_boundary_route(route: CapabilityRoute) -> bool:
    if route.spatial_scope is None:
        return False
    if route.spatial_scope.kind != "administrative_geometry":
        return False
    terms = _route_terms(route)
    return bool(
        terms.intersection(
            {
                "boundary",
                "boundaries",
                "exact",
                "precise",
                "precision",
                "administrative",
            }
        )
    )


###############################################################################
# Map-state requests no ``apply_map_plan`` action can perform: map furniture the
# plan cannot draw, and questions about what is already shown.
_TEXT_ANSWERED_MAP_STATE_WORDS = frozenset(
    {
        "legend",
        "label",
        "labels",
        "annotate",
        "annotation",
        "explain",
        "describe",
        "interpret",
        "summarize",
        "summarise",
    }
)


###############################################################################
def _words(text: str | None) -> set[str]:
    return set(re.findall(r"[a-z]+", (text or "").casefold()))


def _answer_unsupported_map_state_route(
    route: CapabilityRoute,
) -> tuple[CapabilityRoute, str | None]:
    """Answer in text a map-state operation that no map action can perform."""

    unsupported_operation = (
        route.primary_domain is CapabilityDomain.MAP_STATE
        and _TEXT_ANSWERED_MAP_STATE_WORDS & _words(route.operation)
    )
    # No provider returns a legend, so a search for one can only find nothing.
    legend_search = bool(route.capability_queries) and all(
        "legend" in _words(query) for query in route.capability_queries
    )
    if route.task_mode != "execute" or not (unsupported_operation or legend_search):
        return route, None
    return build_conversation_fallback_route(), "map_state_operation_answered_in_text"


###############################################################################
def _normalize_route_semantics(
    route: CapabilityRoute,
) -> tuple[CapabilityRoute, str | None]:
    """Canonicalize model spelling before registry operation/query matching."""

    raw_operation = route.operation
    operation = None
    if raw_operation is not None:
        operation = canonical_mark_operation(
            re.sub(r"[^a-z0-9]+", "_", str(raw_operation).casefold()).strip("_")
        )
    normalized_queries = [
        re.sub(
            r"\s+",
            " ",
            re.sub(r"[^a-z0-9]+", " ", str(query).casefold()),
        ).strip()
        for query in route.capability_queries
        if str(query).strip()
    ]
    changed = operation != raw_operation or normalized_queries != list(
        route.capability_queries
    )
    if not changed:
        return route, None
    return (
        route.model_copy(
            update={
                "operation": operation,
                "capability_queries": normalized_queries,
            }
        ),
        "route_semantics_normalized",
    )


###############################################################################
def _normalize_capability_inventory_route(
    route: CapabilityRoute,
    *,
    user_message: str,
) -> tuple[CapabilityRoute, str | None]:
    """Turn broad catalog questions into discovery-only routes."""

    if (
        route.primary_domain is not CapabilityDomain.PROVIDER_DISCOVERY
        or route.task_mode != "execute"
        or route.presentation != "text"
    ):
        return route, None

    message_terms = set(re.findall(r"[a-z0-9]+", user_message.casefold()))
    asks_inventory = bool(
        message_terms.intersection({"what", "which", "list", "available"})
        and message_terms.intersection(
            {
                "data",
                "dataset",
                "datasets",
                "layer",
                "layers",
                "capability",
                "capabilities",
                "basemap",
                "basemaps",
            }
        )
    ) or (
        "show" in message_terms
        and message_terms.intersection(
            {
                "data",
                "dataset",
                "datasets",
                "layer",
                "layers",
                "capability",
                "capabilities",
                "basemap",
                "basemaps",
            }
        )
    )
    if not asks_inventory:
        return route, None

    generic_terms = {
        "a",
        "an",
        "and",
        "available",
        "basemap",
        "basemaps",
        "can",
        "capabilities",
        "capability",
        "data",
        "dataset",
        "datasets",
        "do",
        "display",
        "for",
        "geospatial",
        "in",
        "layer",
        "layers",
        "list",
        "map",
        "maps",
        "me",
        "load",
        "not",
        "of",
        "on",
        "or",
        "show",
        "supported",
        "the",
        "to",
        "what",
        "which",
        "you",
    }
    target_terms = {
        term
        for target in [
            *route.target_refs,
            *(
                route.spatial_scope.target_refs
                if route.spatial_scope is not None
                else []
            ),
        ]
        for term in re.findall(r"[a-z0-9]+", target.casefold())
    }
    has_specific_subject = bool(message_terms - generic_terms - target_terms)
    operation = "discover_available_map_data"
    if message_terms & {"basemap", "basemaps"} and not message_terms & {
        "layer",
        "layers",
        "data",
        "dataset",
        "datasets",
        "capability",
        "capabilities",
    }:
        return (
            route.model_copy(
                update={"operation": operation, "capability_queries": ["basemap"]}
            ),
            "capability_inventory_route_normalized",
        )
    if route.operation == operation and has_specific_subject:
        return route, None
    if has_specific_subject:
        normalized = route.model_copy(update={"operation": operation})
    else:
        normalized = route.model_copy(
            update={"operation": operation, "capability_queries": []}
        )
    return normalized, "capability_inventory_route_normalized"


###############################################################################
def _normalize_text_only_coordinate_route(
    route: CapabilityRoute,
    *,
    user_message: str,
) -> tuple[CapabilityRoute, str | None]:
    """Keep a plain coordinate lookup from inheriting a provider-data obligation."""

    if route.task_mode != "execute" or route.presentation != "text":
        return route, None

    message_terms = _affirmative_terms(user_message)
    # Coordinates can be the inputs to a measurement, not its requested output.
    if message_terms.intersection({"distance", "bearing", "extent", "area"}):
        return route, None
    query_terms = {
        term
        for query in route.capability_queries
        for term in re.findall(r"[a-z0-9]+", query.casefold())
    }
    if not message_terms.intersection(
        {"coordinate", "coordinates", "latitude", "longitude"}
    ):
        return route, None

    data_terms = _PLACE_SEARCH_DATA_TERMS | {
        "air",
        "data",
        "dataset",
        "elevation",
        "forecast",
        "imagery",
        "layer",
        "layers",
        "precipitation",
        "raster",
        "temperature",
        "vector",
        "weather",
        "wind",
    }
    if message_terms.intersection(data_terms) or query_terms.intersection(data_terms):
        return route, None

    return (
        route.model_copy(
            update={
                "primary_domain": CapabilityDomain.PLACE_SEARCH,
                "secondary_domains": [],
                "presentation": "text",
                "operation": "resolve_location",
                "capability_queries": [],
                "explicit_capability_ids": [],
                "location_mode": "target",
                "spatial_scope": None,
                "filters": {},
            }
        ),
        "text_only_coordinate_lookup_route_normalized",
    )


###############################################################################
def _ranks_retrieved_data(route: CapabilityRoute, active_state: AgentRunState) -> bool:
    """Whether a text ranking asks about data an earlier turn retrieved.

    "Which of those was the deepest?" names no new data and stays on the
    earlier places, or restates the earlier subject and window. A ranking of
    another subject, place or time needs a new fetch.
    """

    if route.analysis is None or route.analysis.kind != "rank":
        return False
    targets = [ref.strip() for ref in route.target_refs if ref.strip()]
    names_no_data = not route.capability_queries and not route.explicit_capability_ids

    def same_data(task: ConversationTask) -> bool:
        if names_no_data:
            # Without a subject the route can only refer to what was shown; a
            # window it states must still be of the same kind.
            requested = route.temporal_scope.mode
            stored = task.temporal_scope.mode if task.temporal_scope else "none"
            return requested in {"none", stored}
        return any(
            same_variable(task.variable, query) for query in route.capability_queries
        ) and same_window(
            task.temporal_scope,
            route.temporal_scope,
            tolerance_seconds=DEFAULT_FRESHNESS_SECONDS,
        )

    return any(
        task.kind == "data"
        and task.status == "completed"
        and bool(task.evidence_refs)
        and all(
            any(same_target(target, known) for known in task.target_ids)
            for target in targets
        )
        and same_data(task)
        for task in active_state.prior_tasks
    )


###############################################################################
def _normalize_text_evidence_inspection_route(
    route: CapabilityRoute,
    *,
    user_message: str,
    active_state: AgentRunState,
) -> tuple[CapabilityRoute, str | None]:
    """Keep saved-evidence inspection from inheriting a provider-fetch obligation."""

    if route.task_mode != "execute" or route.presentation != "text":
        return route, None
    if not active_state.evidence_refs:
        return route, None

    # The route model declares evidence inspection with operation
    # inspect_evidence; an explicit "inspect the evidence" request also counts,
    # and so does ranking the data an earlier turn already retrieved.
    message_terms = set(re.findall(r"[a-z0-9]+", user_message.casefold()))
    if (
        route.operation != "inspect_evidence"
        and not {"inspect", "evidence"}.issubset(message_terms)
        and not _ranks_retrieved_data(route, active_state)
    ):
        return route, None

    return (
        route.model_copy(
            update={
                "primary_domain": CapabilityDomain.DATA_RETRIEVAL,
                "secondary_domains": [],
                "presentation": "text",
                "operation": "inspect_evidence",
                "capability_queries": [],
                "explicit_capability_ids": [],
                "location_mode": "none",
                "spatial_scope": None,
                "temporal_scope": route.temporal_scope.model_copy(
                    update={
                        "mode": "none",
                        "reference_time_iso": None,
                        "start_time_iso": None,
                        "end_time_iso": None,
                        "granularity": "none",
                        "aggregation": "none",
                    }
                ),
                "target_refs": [],
                "filters": {},
            }
        ),
        "text_evidence_inspection_route_normalized",
    )


###############################################################################
def _normalize_data_bearing_map_route(
    route: CapabilityRoute,
    *,
    user_message: str = "",
    requests_entities: bool = False,
) -> tuple[CapabilityRoute, str | None]:
    """Keep data-bearing requests on a route eligible for data tools."""

    operation = str(route.operation or "").strip().casefold()
    if route.task_mode != "execute":
        return route, None

    route_domains = {route.primary_domain, *route.secondary_domains}
    if (
        requests_entities
        and route.primary_domain
        in {CapabilityDomain.PLACE_SEARCH, CapabilityDomain.MAP_RENDERING}
        and not route_domains.intersection(
            {CapabilityDomain.DATA_RETRIEVAL, CapabilityDomain.SPATIAL_ANALYSIS}
        )
    ):
        # "Locate the airports in Switzerland" names provider records; a
        # place or viewport route would never expose a data tool for them.
        secondary_domains = [
            *(
                [CapabilityDomain.MAP_RENDERING]
                if route.presentation in {"map", "both"}
                else []
            ),
            CapabilityDomain.DATA_RETRIEVAL,
        ]
        return (
            route.model_copy(
                update={
                    "primary_domain": CapabilityDomain.PLACE_SEARCH,
                    "secondary_domains": secondary_domains,
                }
            ),
            "catalog_entity_route_normalized",
        )

    if route.primary_domain is CapabilityDomain.PLACE_SEARCH:
        message_terms = _affirmative_terms(user_message)
        query_terms = {
            term
            for query in route.capability_queries
            for term in re.findall(r"[a-z0-9]+", query.casefold())
        }
        # The model's POI queries do not turn "where is the Colosseum" into a
        # category search; only the user's words can.
        position_only = _asks_named_place_position(route, user_message)
        data_query = bool(
            message_terms.intersection(_PLACE_SEARCH_DATA_TERMS)
            or (
                position_only is False
                and query_terms.intersection(_PLACE_SEARCH_DATA_TERMS)
            )
            or (
                position_only is False
                and any(
                    query.strip().casefold()
                    in {"overpass_poi_amenities", "points of interest"}
                    for query in route.capability_queries
                )
            )
        )
        if data_query:
            secondary_domains: list[CapabilityDomain] = []
            if route.presentation in {"map", "both"}:
                secondary_domains.append(CapabilityDomain.MAP_RENDERING)
            secondary_domains.extend(
                [
                    CapabilityDomain.DATA_RETRIEVAL,
                    *(
                        domain
                        for domain in route.secondary_domains
                        if domain
                        not in {
                            CapabilityDomain.MAP_RENDERING,
                            CapabilityDomain.DATA_RETRIEVAL,
                        }
                    ),
                ]
            )
            return (
                route.model_copy(update={"secondary_domains": secondary_domains[:3]}),
                "data_bearing_place_search_route_normalized",
            )

    if route.presentation not in {"map", "both"}:
        return route, None

    # Adding a named provider's layer ("add the RainViewer radar") asks for
    # that provider's data on the map, not for a provider-layer listing.
    if (
        route.primary_domain
        not in {
            CapabilityDomain.MAP_STATE,
            CapabilityDomain.MAP_RENDERING,
            CapabilityDomain.PROVIDER_DISCOVERY,
        }
        or operation != "add_layer"
        or not (route.capability_queries or route.explicit_capability_ids)
    ):
        return route, None
    secondary_domains = list(route.secondary_domains)
    if CapabilityDomain.DATA_RETRIEVAL not in secondary_domains:
        secondary_domains.append(CapabilityDomain.DATA_RETRIEVAL)
    return (
        route.model_copy(
            update={
                "primary_domain": CapabilityDomain.MAP_RENDERING,
                "secondary_domains": secondary_domains[:3],
            }
        ),
        "data_bearing_map_route_normalized",
    )


###############################################################################
def _normalize_recent_scope(
    route: CapabilityRoute,
) -> tuple[CapabilityRoute, str | None]:
    """Treat undated recent-feed intent as current, not historical."""

    update: dict[str, object] = {}
    reason: str | None = None
    temporal = _recent_scope_as_current(route.temporal_scope)
    if temporal is not None:
        update["temporal_scope"] = temporal
        reason = "recent_scope_normalized_to_current"
    requirements = [
        requirement.model_copy(update={"temporal_scope": scope})
        if requirement.temporal_scope is not None
        and (scope := _recent_scope_as_current(requirement.temporal_scope)) is not None
        else requirement
        for requirement in route.target_requirements
    ]
    if requirements != route.target_requirements:
        update["target_requirements"] = requirements
        reason = "recent_scope_normalized_to_current"
    return (route.model_copy(update=update), reason) if update else (route, None)


###############################################################################
TEMPORAL_FILTER_UNPARSEABLE = "temporal_filter_unparseable"
ROUTE_COPIED_EXAMPLE = "route_copied_prompt_example"
# Words that refer to a map layer generically rather than naming one.
_LAYER_REFERENCE_WORDS = frozenset({"layer", "overlay", "map", "data", "marker"})
# Filter keys a route model uses for the requested period instead of
# temporal_scope. Providers never read time from filters, so a date left there
# silently becomes a current-feed query.
_RANGE_FILTER_KEYS = frozenset({"date_range", "time_range", "period", "dates", "date"})
_START_FILTER_KEYS = frozenset(
    {
        "start",
        "start_date",
        "start_time",
        "start_time_iso",
        "from",
        "from_date",
        "since",
    }
)
_END_FILTER_KEYS = frozenset(
    {"end", "end_date", "end_time", "end_time_iso", "to", "to_date", "until"}
)
_AMBIGUOUS_TIME_KEYS = frozenset({"start", "end", "from", "to", "since", "until"})
_RANGE_SEPARATOR = re.compile(r"\s*(?:/|\.\.|\bto\b|\buntil\b|\s[-–—]\s)\s*", re.I)
_DATE_FORMATS = ("%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%d %b %Y", "%B %d %Y")


###############################################################################
def _lift_temporal_filters(
    route: CapabilityRoute,
) -> tuple[CapabilityRoute, str | None]:
    """Move a requested period from ``filters`` into ``temporal_scope``.

    A date-only end includes that whole day. An unreadable period rejects the
    route so the model restates it, instead of the run querying current data.
    """

    keys = {str(key).casefold(): key for key in route.filters}
    found = [
        keys[k]
        for k in keys
        if k in _RANGE_FILTER_KEYS | _START_FILTER_KEYS | _END_FILTER_KEYS
        # "from"/"to" also name route endpoints; only a date makes them time.
        and (
            k not in _AMBIGUOUS_TIME_KEYS
            or _filter_time(route.filters[keys[k]], end_of_day=False) is not None
        )
    ]
    if not found:
        return route, None
    start_value: object = None
    end_value: object = None
    for key in found:
        value: object = route.filters[key]
        name = str(key).casefold()
        if name in _START_FILTER_KEYS:
            start_value = value
        elif name in _END_FILTER_KEYS:
            end_value = value
        elif isinstance(value, dict):
            lowered: dict[str, object] = {
                str(k).casefold(): v
                for k, v in cast(dict[object, object], value).items()
            }
            start_value = next(
                (
                    lowered[k]
                    for k in ("start", "from", "begin", "start_date")
                    if k in lowered
                ),
                None,
            )
            end_value = next(
                (
                    lowered[k]
                    for k in ("end", "to", "until", "end_date")
                    if k in lowered
                ),
                None,
            )
        elif isinstance(value, (list, tuple)):
            bounds = list(cast(list[object] | tuple[object, ...], value))
            if len(bounds) != 2:
                return route, TEMPORAL_FILTER_UNPARSEABLE
            start_value, end_value = bounds
        elif isinstance(value, str):
            parts = _RANGE_SEPARATOR.split(value.strip(), maxsplit=1)
            start_value = parts[0]
            end_value = parts[1] if len(parts) == 2 else parts[0]
    start = _filter_time(start_value, end_of_day=False)
    end = _filter_time(end_value, end_of_day=True)
    if (start_value is not None and start is None) or (
        end_value is not None and end is None
    ):
        return route, TEMPORAL_FILTER_UNPARSEABLE
    if start is None and end is None:
        return route, TEMPORAL_FILTER_UNPARSEABLE
    if start is not None and end is not None and end <= start:
        return route, TEMPORAL_FILTER_UNPARSEABLE
    filters = {key: value for key, value in route.filters.items() if key not in found}
    scope = route.temporal_scope
    update: dict[str, object] = {"mode": "historical"}
    if scope.start_time_iso is None and start is not None:
        update["start_time_iso"] = start
    if scope.end_time_iso is None and end is not None:
        update["end_time_iso"] = end
    return (
        route.model_copy(
            update={
                "filters": filters,
                "temporal_scope": scope.model_copy(update=update),
            }
        ),
        "temporal_filter_lifted_to_scope",
    )


###############################################################################
_MONTH = (
    r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|"
    r"aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\.?"
)
_ISO_DATE = r"\d{4}-\d{2}-\d{2}"
_RANGE_WORD = r"\s*(?:to|until|through|thru|and|[-–—/])\s*"
_MESSAGE_PERIODS = (
    # "March 1 to March 7, 2024", "March 1 - 7, 2024", "Mar 1, 2024 to Mar 7, 2024"
    re.compile(
        rf"\b(?P<m1>{_MONTH})\s+(?P<d1>\d{{1,2}})(?:st|nd|rd|th)?(?:,?\s+(?P<y1>\d{{4}}))?"
        rf"{_RANGE_WORD}(?:(?P<m2>{_MONTH})\s+)?(?P<d2>\d{{1,2}})(?:st|nd|rd|th)?,?\s+(?P<y2>\d{{4}})\b",
        re.IGNORECASE,
    ),
    # "1 to 7 March 2024", "1 March 2024 - 7 March 2024"
    re.compile(
        rf"\b(?P<d1>\d{{1,2}})(?:\s+(?P<m1>{_MONTH}))?(?:\s+(?P<y1>\d{{4}}))?"
        rf"{_RANGE_WORD}(?P<d2>\d{{1,2}})\s+(?P<m2>{_MONTH})\s+(?P<y2>\d{{4}})\b",
        re.IGNORECASE,
    ),
    re.compile(rf"\b(?P<iso1>{_ISO_DATE}){_RANGE_WORD}(?P<iso2>{_ISO_DATE})\b"),
)


###############################################################################
def _message_period(user_message: str) -> tuple[str, str] | None:
    """The explicit calendar range a message states, as ISO bounds (end exclusive)."""

    for pattern in _MESSAGE_PERIODS:
        match = pattern.search(user_message)
        if match is None:
            continue
        parts = match.groupdict()
        if parts.get("iso1"):
            first, last = str(parts["iso1"]), str(parts["iso2"])
        else:
            month_2 = parts.get("m2") or parts.get("m1")
            month_1 = parts.get("m1") or month_2
            year_2 = str(parts["y2"])
            year_1 = parts.get("y1") or year_2
            first = f"{month_1} {parts['d1']} {year_1}"
            last = f"{month_2} {parts['d2']} {year_2}"
        start = _calendar_day(first)
        end = _calendar_day(last)
        if start is None or end is None or end < start:
            return None
        return (
            start.strftime("%Y-%m-%dT%H:%M:%SZ"),
            (end + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
    return None


###############################################################################
def _calendar_day(text: str) -> datetime | None:
    cleaned = re.sub(r"\.", "", text.strip())
    for pattern in ("%Y-%m-%d", "%B %d %Y", "%b %d %Y"):
        try:
            return datetime.strptime(cleaned, pattern).replace(tzinfo=UTC)
        except ValueError:
            continue
    if re.match(r"(?i)sept\b", cleaned):
        return _calendar_day("Sep" + cleaned[4:])
    return None


###############################################################################
def _apply_message_period(
    route: CapabilityRoute, user_message: str
) -> tuple[CapabilityRoute, str | None]:
    """Apply a calendar range the user stated when the route dropped it.

    Providers read time only from temporal_scope; a stated period missing
    there silently becomes a query of the current feed.
    """

    scope = route.temporal_scope
    if (
        route.task_mode != "execute"
        or scope.start_time_iso is not None
        or scope.end_time_iso is not None
        or scope.reference_time_iso is not None
        or scope.mode == "forecast"
        or not route_allows_capability_execution(route)
    ):
        return route, None
    period = _message_period(user_message)
    if period is None:
        return route, None
    return (
        route.model_copy(
            update={
                "temporal_scope": scope.model_copy(
                    update={
                        "mode": "historical",
                        "start_time_iso": period[0],
                        "end_time_iso": period[1],
                    }
                )
            }
        ),
        "message_period_applied",
    )


###############################################################################
def _filter_time(value: object, *, end_of_day: bool) -> str | None:
    """An ISO-8601 UTC instant for a filter date, or None when unreadable."""

    text = str(value or "").strip()
    if not text:
        return None
    parsed: datetime | None = None
    date_only = False
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        date_only = len(text) <= 10
    except ValueError:
        for pattern in _DATE_FORMATS:
            try:
                parsed = datetime.strptime(text, pattern)
            except ValueError:
                continue
            date_only = True
            break
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    if date_only and end_of_day:
        parsed += timedelta(days=1)
    return parsed.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


###############################################################################
def _recent_scope_as_current(temporal: AgentTemporalScope) -> AgentTemporalScope | None:
    """Return the current-mode repair of an undated recent scope, if it needs one."""

    granularity = temporal.granularity.strip().casefold()
    aggregation = temporal.aggregation.strip().casefold()
    has_explicit_time = any(
        value is not None
        for value in (
            temporal.reference_time_iso,
            temporal.start_time_iso,
            temporal.end_time_iso,
        )
    )
    recent_markers = {"current", "latest", "live", "near_real_time", "recent"}
    if (
        temporal.mode == "historical"
        and not has_explicit_time
        and (granularity in recent_markers or aggregation in recent_markers)
    ):
        return temporal.model_copy(update={"mode": "current"})
    return None


###############################################################################
def _prune_target_requirements(
    route: CapabilityRoute,
) -> CapabilityRoute:
    """Drop per-target scopes whose target a later normalization removed."""

    known = {normalize_target_key(ref) for ref in route.target_refs}
    kept = [
        requirement
        for requirement in route.target_requirements
        if normalize_target_key(requirement.target_ref) in known
    ]
    if len(kept) == len(route.target_requirements):
        return route
    return route.model_copy(update={"target_requirements": kept})


###############################################################################
def _normalize_metadata_only_analysis_route(
    route: CapabilityRoute,
) -> tuple[CapabilityRoute, str | None]:
    """Keep metadata-only analytical operations on a text-capable route."""

    if (
        route.task_mode != "execute"
        or route.operation != "estimate_solar_potential"
        or route.presentation not in {"map", "both"}
    ):
        return route, None

    secondary_domains = [
        domain
        for domain in route.secondary_domains
        if domain is not CapabilityDomain.MAP_RENDERING
    ]
    return (
        route.model_copy(
            update={
                "presentation": "text",
                "secondary_domains": secondary_domains,
            }
        ),
        "metadata_only_analysis_route_normalized",
    )


###############################################################################
def _normalize_location_map_route(
    route: CapabilityRoute,
    *,
    user_message: str = "",
    requests_entities: bool = False,
) -> tuple[CapabilityRoute, str | None]:
    """Keep location-only map requests on the map-planning route.

    A model can describe a request to display a resolved place as a geocoding
    operation.  That route is a data route and therefore filters out the
    metadata-only location resolver when a render is required, leaving no
    eligible capability and no path to ``apply_map_plan``.  Normalize only the
    bounded location-only vocabulary; data-bearing place-search requests keep
    their original route.
    """

    position_only = _asks_named_place_position(route, user_message)
    if (
        requests_entities
        # Marking keeps its own location-only route below.
        or is_mark_locations_operation(route.operation)
        or route.task_mode != "execute"
        or route.presentation not in {"map", "both"}
        or route.primary_domain is not CapabilityDomain.PLACE_SEARCH
        or (
            not position_only
            and any(
                domain is not CapabilityDomain.MAP_RENDERING
                for domain in route.secondary_domains
            )
        )
    ):
        return route, None
    operation = str(route.operation or "").strip().casefold()
    message_terms = _affirmative_terms(user_message)
    display_terms = _LOCATION_MAP_DISPLAY_TERMS
    data_terms = _LOCATION_MAP_DATA_TERMS
    raw_landmark_display = (
        route.primary_domain is CapabilityDomain.PLACE_SEARCH
        and route.presentation in {"map", "both"}
        and bool(message_terms.intersection(display_terms))
        and not bool(message_terms.intersection(data_terms))
    )
    location_operations = {
        "geocode",
        "locate",
        "resolve_location",
        "resolve_place",
    }
    route_data_queries = {
        "amenities",
        "amenity search",
        "overpass_poi_amenities",
        "poi",
        "points of interest",
    }
    location_queries = {
        str(query).strip().casefold()
        for query in route.capability_queries
        if str(query).strip()
    }
    location_query_vocabulary = {
        "coordinates",
        "geocoding",
        "landmark lookup",
        "location lookup",
        "map viewport",
        "map view of a named feature",
        "place search",
        "reverse geocoding",
    }
    if not (
        position_only
        or raw_landmark_display
        or (
            operation in location_operations
            and not bool(location_queries.intersection(route_data_queries))
            and not bool(message_terms.intersection(data_terms))
        )
        or (
            location_queries
            and location_queries <= location_query_vocabulary
            and "place search" in location_queries
        )
    ):
        return route, None
    return (
        route.model_copy(
            update={
                "primary_domain": CapabilityDomain.MAP_RENDERING,
                "secondary_domains": [],
                "capability_queries": ["place search", "map viewport"],
                "operation": "show_location_on_map",
            }
        ),
        "location_map_route_normalized",
    )


###############################################################################
def _asks_named_place_position(route: CapabilityRoute, user_message: str) -> bool:
    """Whether the request asks where one named place is: a marker or its coordinates.

    "Locate the Colosseum, mark it and give its latitude" is a place lookup the
    geocoder answers, even when the route model proposes POI queries. A
    category ("museums"), a radius or several targets keep the data route.
    """

    if (
        route.task_mode != "execute"
        or route.presentation not in {"map", "both"}
        or len(route.target_refs) != 1
        or (route.spatial_scope is not None and route.spatial_scope.kind != "point")
    ):
        return False
    terms = _affirmative_terms(user_message)
    if terms.intersection(_PLACE_SEARCH_DATA_TERMS) or terms.intersection(
        {"find", "search", "near", "nearby", "nearest", "closest", "within", "around"}
    ):
        return False
    if not (mentions_coordinates(user_message) or _asks_for_marker(user_message)):
        return False
    target = normalize_target_key(re.split(r",", route.target_refs[0], maxsplit=1)[0])
    return bool(target) and target in normalize_target_key(user_message)


###############################################################################
def _asks_for_marker(user_message: str) -> bool:
    return bool({"marker", "pin"} & _affirmative_terms(user_message))


###############################################################################
def _copies_route_example(route: CapabilityRoute, user_message: str) -> bool:
    """Whether the route carries a worked-example value the user never wrote.

    The routing prompt shows "the station" and "OpenStreetMap cafes"; a model
    that returns them for "Show this point…" copied the example instead of
    reading the request, and every later step would serve the example.
    """

    said = _content_words(user_message)
    copied = {
        normalize_target_key(value)
        for value in (*ROUTE_EXAMPLE_TARGETS, *ROUTE_EXAMPLE_QUERIES)
    }
    # The user's own words, in any order ("cafes from OpenStreetMap near the
    # station"), make the same value the request rather than a copy.
    return any(
        normalize_target_key(value) in copied and not _content_words(value) <= said
        for value in (*route.target_refs, *route.capability_queries)
    )


###############################################################################
def _content_words(text: str) -> set[str]:
    """Words of ``text`` without articles, with a plural "s" folded away."""

    return {
        word[:-1] if len(word) > 3 and word.endswith("s") else word
        for word in normalize_target_key(text).split()
        if word not in {"the", "a", "an"}
    }


###############################################################################
def _stated_coordinate_pairs(user_message: str) -> list[str]:
    """Every valid coordinate pair the message states, as "lat, lon" refs."""

    text = affirmative_request_text(user_message)
    spans = [
        match.group(0)
        for pattern in (LABELED_COORDINATE_PAIR_RE, _INLINE_COORDINATE_PAIR)
        for match in pattern.finditer(text)
    ]
    pairs: list[str] = []
    for span in spans:
        values = coordinate_values(span)
        if values is None:
            continue
        ref = f"{values[0]:.10g}, {values[1]:.10g}"
        if parse_coordinate_pair(ref) is not None and ref not in pairs:
            pairs.append(ref)
    return pairs


# "within 300 metres of a hospital", up to where the clause names its area.
_WITHIN_DISTANCE_OF = re.compile(
    r"\bwithin\s+\d[\d.,]*\s*[a-z]+\s+(?:of|from)\s+"
    r"(?P<what>.+?)(?=\s+(?:in|near|around|across)\b|[,.;:?!]|$)",
    re.IGNORECASE,
)


###############################################################################
def _separate_join_distance(
    route: CapabilityRoute, *, user_message: str
) -> tuple[CapabilityRoute, str | None]:
    """Keep a distance between two datasets out of the search area.

    "Pharmacies in central Bologna within 300 metres of a hospital" searches
    the whole centre for both; 300 metres around its midpoint finds neither.
    """

    scope = route.spatial_scope
    if (
        scope is None
        or scope.distance_m is None
        or "spatial_join" not in route.geometry_operations
        or not (phrases := _WITHIN_DISTANCE_OF.findall(user_message))
    ):
        return route, None
    # The scope may name the other dataset ("hospitals") instead of a place.
    datasets = set(normalize_target_key(" ".join(route.capability_queries)).split())
    scope_places = [
        ref
        for ref in scope.target_refs
        if ref in route.target_refs
        or not datasets.issuperset(normalize_target_key(ref).split())
    ]
    places = {
        word
        for ref in [*route.target_refs, *scope_places]
        for word in normalize_target_key(ref).split()
        if len(word) > 2
    }
    if any(
        places.intersection(normalize_target_key(phrase).split()) for phrase in phrases
    ):
        return route, None
    return (
        route.model_copy(
            update={
                "spatial_scope": scope.model_copy(
                    update={
                        "kind": "bbox",
                        "relationship": "in",
                        "distance_m": None,
                        "target_refs": scope_places or list(route.target_refs),
                    }
                )
            }
        ),
        "join_distance_kept_out_of_search_area",
    )


###############################################################################
def _ground_stated_coordinates(
    route: CapabilityRoute, *, user_message: str
) -> tuple[CapabilityRoute, str | None]:
    """Target the one coordinate pair the user stated when the route named another place.

    "Show latitude 41.8902, longitude 12.4922" names a point; a route model
    that invents a target for it ("the station") would look up a place the
    user never mentioned. Only a route none of whose targets is a coordinate
    pair or a place named in the message is replaced.
    """

    if (
        route.task_mode != "execute"
        or route.location_mode == "none"
        or not route.target_refs
    ):
        return route, None
    pairs = _stated_coordinate_pairs(user_message)
    if len(pairs) != 1:
        return route, None
    message_key = normalize_target_key(user_message)
    if any(
        parse_coordinate_pair(ref) is not None
        or (
            (key := normalize_target_key(re.split(r",", ref, maxsplit=1)[0]))
            and key in message_key
        )
        for ref in route.target_refs
    ):
        return route, None
    scope = route.spatial_scope
    return (
        route.model_copy(
            update={
                "target_refs": pairs,
                "target_requirements": [],
                "spatial_scope": (
                    scope.model_copy(update={"target_refs": pairs})
                    if scope is not None and scope.target_refs
                    else scope
                ),
                "obligations": [
                    item.model_copy(update={"target_refs": pairs})
                    if item.target_refs
                    else item
                    for item in route.obligations
                ],
            }
        ),
        "stated_coordinates_targeted",
    )


###############################################################################
def _ground_marker_request(
    route: CapabilityRoute,
    *,
    user_message: str,
    active_session: MapSession | None = None,
) -> tuple[CapabilityRoute, str | None]:
    """Make a location-only map route mark its places when the user asks for a marker.

    "Show this point with one marker" names a marker in the user's words; a
    route model that calls it map rendering would frame the place without
    one. Only location-only map routes qualify, and only places the user named
    (or coordinates): "museum markers near the Louvre" asks for data records.
    A current-map edit qualifies when no target names a layer on that map:
    "mark the Brandenburg Gate" pins a place, "a marker legend for the
    earthquakes layer" edits a layer.
    """

    if (
        is_mark_locations_operation(route.operation)
        or route.task_mode != "execute"
        or route.presentation not in {"map", "both"}
        or route.primary_domain
        not in {CapabilityDomain.MAP_RENDERING, CapabilityDomain.MAP_STATE}
        or route.secondary_domains
        or route.analysis is not None
        or not route.target_refs
        or (route.spatial_scope is not None and route.spatial_scope.kind != "point")
        or not _asks_for_marker(user_message)
    ):
        return route, None
    if route.primary_domain is CapabilityDomain.MAP_STATE:
        if active_session is None:
            return route, None
        layer_words = {
            word
            for instance in active_session.overlay_collection.instances
            # The app's own marker layer names no dataset.
            if instance.instance_id != PLACE_MARKERS_INSTANCE_ID
            for name in (
                instance.label,
                instance.capability_id.replace("_", " "),
            )
            for word in _content_words(name)
        } - _LAYER_REFERENCE_WORDS
        # "the earthquakes layer" names the "USGS Earthquakes" layer.
        if any(_content_words(ref) & layer_words for ref in route.target_refs):
            return route, None
    target_words = {
        word for ref in route.target_refs for word in normalize_target_key(ref).split()
    }
    # A category word outside the place's own name ("museum markers") asks for
    # records; inside it ("the British Museum") it is the place.
    # A coordinate can have a descriptive name ("Tokyo Station") outside
    # its numeric target ref. A single explicit pin needs no category lookup.
    coordinate_pin = (
        len(route.target_refs) == 1
        and parse_coordinate_pair(route.target_refs[0]) is not None
        and not route.capability_queries
        and not route.explicit_capability_ids
    )
    if (
        not coordinate_pin
        and (
            _affirmative_terms(user_message)
            & (_PLACE_SEARCH_DATA_TERMS | _LOCATION_MAP_DATA_TERMS)
        )
        - target_words
    ):
        return route, None
    message_key = normalize_target_key(user_message)
    if not all(
        parse_coordinate_pair(ref) is not None
        or (
            (key := normalize_target_key(re.split(r",", ref, maxsplit=1)[0]))
            and key in message_key
        )
        for ref in route.target_refs
    ):
        return route, None
    return (
        route.model_copy(update={"operation": MARK_LOCATIONS_OPERATION}),
        "marker_request_grounded",
    )


###############################################################################
def _concrete_scope_kind(
    route: CapabilityRoute, active_state: AgentRunState
) -> str | None:
    """Return a concrete provider scope only after location resolution."""

    scope = route.spatial_scope
    if scope is None:
        return None
    if scope.kind in {"administrative_geometry", "feature_geometry", "point"}:
        # A point-framed request about an area (for example radar) must keep
        # bbox/viewport providers, matching the catalog tool handler lowering.
        location = _single_known_location(active_state)
        return "bbox" if location is not None and location.bbox else None
    if scope.kind == "radius":
        # Radius is a user-facing semantic scope. Provider contracts receive
        # the bounded bbox produced from it after location binding.
        return "bbox" if _single_known_location(active_state) is not None else None
    return scope.kind

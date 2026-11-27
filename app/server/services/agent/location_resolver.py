from __future__ import annotations

import asyncio
import math
import re
from difflib import SequenceMatcher
from typing import Any, cast

from server.common.typing import is_json_object, json_object

from typing import Sequence

from server.common.logger import logger as LOGGER
from server.domain.agent.decision import (
    CLARIFICATION_MAX_OPTIONS,
    ClarificationRequest,
    LocationHierarchy,
    LocationHierarchyEntry,
    REVERSE_GEOCODER_SOURCE,
    LocationResolutionProvenance,
    ResolvedLocation,
)
from server.common.identifiers import normalize_target_key
from server.contracts.location import LocationSignal
from server.services.geospatial.nominatim import NominatimService
from server.services.catalog.loader import (
    find_macro_region_entry,
    load_reference_catalog,
)

# Reason for a target the geocoder never matched, as opposed to an ambiguity.
NO_CANDIDATE_REASON = (
    "The geocoder returned no candidate matching the most specific target "
    "and its parent context."
)

_ORDINAL_SUFFIX = re.compile(r"\b(\d+)(?:st|nd|rd|th|e|er|re|eme|ere|o|a)\b")


###############################################################################
def find_macro_region(text: str) -> ResolvedLocation | None:
    region = find_macro_region_entry(text)
    if region is None:
        return None
    w, south, e, north = region.bbox
    return ResolvedLocation(
        label=region.name,
        latitude=(south + north) / 2,
        longitude=(w + e) / 2,
        bbox=list(region.bbox),
        location_type="macro_region",
        source="aegis_macro_regions",
        bbox_source="aegis_macro_regions",
        confidence=1.0,
    )


###############################################################################
class LocationResolver:
    SPECIFICITY_BY_SIGNAL_TYPE = {
        "coordinates": 6,
        "address": 5,
        "airport": 5,
        "feature": 5,
        "landmark": 5,
        "poi": 5,
        "river": 5,
        "road": 5,
        "street": 5,
        "station": 5,
        "neighborhood": 4,
        "district": 4,
        "municipality": 3,
        "city": 3,
        "county": 2,
        "province": 2,
        "state": 2,
        "region": 2,
        "administrative_geometry": 2,
        "country": 1,
        "deictic": 0,
    }
    # Wording that points back at the conversation's active place.
    REFERENCE_CUE_PATTERN = re.compile(
        r"\b(?:there|here|nearby|(?:this|that|same) (?:city|town|area|place|district))\b"
    )
    # A parent named in the same phrase ("the Colosseum in Rome").
    EXPLICIT_PARENT_PATTERN = re.compile(r"\b(?:in|at|near|within)\b")
    REFERENCE_FILLER_WORDS = frozenset(
        {"the", "a", "an", "main", "local", "nearest", "closest", "of", "city", "town"}
    )
    # Common nouns that name no specific place on their own.
    GENERIC_FEATURE_WORDS = frozenset(
        {
            "centre",
            "center",
            "downtown",
            "station",
            "airport",
            "port",
            "harbor",
            "harbour",
            "square",
            "hospital",
            "stadium",
            "park",
            "university",
            "museum",
            "market",
            "cathedral",
            "church",
            "bridge",
            "hall",
            "old",
            "historic",
            "train",
            "bus",
            "railway",
        }
    )
    # A city's centre is the city itself: these phrases are never geocoded
    # literally, and a city name before or after them selects that city.
    CENTRE_PHRASES = tuple(
        tuple(phrase.split())
        for phrase in (
            "city centre",
            "city center",
            "town centre",
            "town center",
            "historic centre",
            "historic center",
            "old town",
            "centre",
            "center",
            "downtown",
        )
    )
    CENTRE_FILLER_WORDS = frozenset({"the", "a", "an", "of", "in", "at"})
    AMBIGUOUS_SIGNAL_TYPES = frozenset({"street", "road", "address", "feature"})
    # Two readings of an ambiguous signal that land farther apart than this
    # (degrees) are a genuine ambiguity worth asking about.
    AMBIGUOUS_PARENT_MAX_SEPARATION_DEGREES = 0.25
    MAX_RELATIONSHIP_PROBES = 3
    DEICTIC_SIGNAL_TYPES = frozenset({"deictic"})
    DISTRICT_RESULT_TYPES = frozenset(
        {
            "neighbourhood",
            "neighborhood",
            "suburb",
            "quarter",
            "city_district",
            "district",
            "borough",
            "locality",
        }
    )
    DISTRICT_ADDRESS_TYPES = frozenset(
        {
            "neighbourhood",
            "neighborhood",
            "suburb",
            "quarter",
            "city_district",
            "district",
            "borough",
            "locality",
        }
    )
    ADMINISTRATIVE_RESULT_TYPES = frozenset(
        {"country", "state", "region", "county", "province", "administrative"}
    )
    CITY_RESULT_TYPES = frozenset({"city", "town", "village", "municipality", "hamlet"})
    # First-level subdivisions that are exactly one city (Tokyo Metropolis,
    # federal cities, city-states).  Geocoder fields cannot tell these apart
    # from a same-named state such as US-NY or BR-SP, so a state-level
    # candidate satisfies a city target only by its own ISO 3166-2 code.
    # DE-HB and BE-BRU are excluded: each spans more than one city.
    CITY_SUBDIVISION_CODES = frozenset(
        {
            "ar-c",
            "at-9",
            "cn-bj",
            "cn-sh",
            "cz-10",
            "de-be",
            "de-hh",
            "jp-13",
            "kr-11",
            "mx-cmx",
            "ru-mow",
            "ru-spe",
            "th-10",
            "ua-30",
        }
    )
    # A city subdivision's boundary can span remote territory (Tokyo
    # Metropolis reaches the Ogasawara Islands near 20N), so its extent is
    # clamped to this half-span in degrees around the geocoded centre.
    CITY_SUBDIVISION_MAX_HALF_SPAN_DEGREES = 0.75
    GENERIC_TARGET_DESCRIPTORS = frozenset(
        {
            "site",
            "location",
            "place",
            "facility",
            "premises",
            "campus",
            "office",
            "headquarters",
            "hq",
            "district",
            "mount",
            "neighborhood",
            "neighbourhood",
            "quarter",
            "borough",
            "area",
            "zona",
            "quartiere",
        }
    )
    COUNTRY_ALIASES: dict[str, frozenset[str]] = {
        "united kingdom": frozenset({"uk", "u k", "gb", "great britain", "britain"}),
        "united states": frozenset({"us", "u s", "usa", "america"}),
        "italy": frozenset({"italia", "italie", "it"}),
        "germany": frozenset({"deutschland", "allemagne", "de"}),
        "france": frozenset({"fr", "republique francaise"}),
        "spain": frozenset({"espana", "españa", "es"}),
        "netherlands": frozenset({"holland", "nederland", "nl"}),
        "australia": frozenset({"au"}),
        "canada": frozenset({"ca"}),
        "iceland": frozenset({"island", "is"}),
        "japan": frozenset({"nihon", "nippon", "jp"}),
        "switzerland": frozenset({"schweiz", "suisse", "svizzera", "ch"}),
        "georgia": frozenset({"ge"}),
    }

    # -------------------------------------------------------------------------
    def __init__(self, *, nominatim_service: NominatimService | None = None) -> None:
        self.nominatim_service = nominatim_service or NominatimService()
        self._catalog_codes: dict[str, str] | None = None

    # -------------------------------------------------------------------------
    async def reverse_geocode(
        self, location: ResolvedLocation
    ) -> ResolvedLocation | None:
        """Name the place at ``location``: its settlement, region and country.

        Uses the resolver's keyless Nominatim service, whose request pacing,
        User-Agent and cache follow the provider usage policy, at settlement
        zoom (the parameters ``NominatimService.reverse_place`` uses, so both
        share one cached response).  Returns ``location`` with ``city``,
        ``country`` and the names as hierarchy parents, or None when the
        geocoder names nothing there (open sea, outage).
        """

        params = {
            "lat": f"{location.latitude:.5f}",
            "lon": f"{location.longitude:.5f}",
            "format": "jsonv2",
            "zoom": "10",
            "addressdetails": "1",
            "accept-language": "en",
        }
        response = await asyncio.to_thread(
            self.nominatim_service.perform_reverse_request, params
        )
        address = response.get("address") if response else None
        if not is_json_object(address):
            return None

        def component(*keys: str) -> str | None:
            return next(
                (
                    str(address[key]).strip()
                    for key in keys
                    if str(address.get(key) or "").strip()
                ),
                None,
            )

        names = [
            (kind, value)
            for kind, value in (
                (
                    "city",
                    component("city", "town", "village", "municipality", "hamlet"),
                ),
                ("region", component("state", "region", "province", "county")),
                ("country", component("country")),
            )
            if value
        ]
        if not names:
            return None
        target = (
            location.hierarchy.target
            if location.hierarchy is not None
            else LocationHierarchyEntry(
                signal_type=location.location_type or "coordinates",
                raw_value=location.label,
                normalized_value=location.label,
                confidence=location.confidence,
                source=location.source,
            )
        )
        parents = [
            LocationHierarchyEntry(
                signal_type=kind,
                raw_value=value,
                normalized_value=value,
                confidence=location.confidence,
                source=REVERSE_GEOCODER_SOURCE,
                canonical_label=value,
            )
            for kind, value in names
        ]
        found = dict(names)
        return location.model_copy(
            update={
                "city": found.get("city"),
                "country": found.get("country"),
                "hierarchy": LocationHierarchy(target=target, parents=parents),
            }
        )

    # -------------------------------------------------------------------------
    async def resolve_location_signals(
        self,
        location_signals: list[LocationSignal],
        memory_snapshot: dict[str, Any],
    ) -> ResolvedLocation | ClarificationRequest:
        if not location_signals:
            active = json_object(memory_snapshot.get("active_location"))
            remembered = self._location_from_memory(active)
            if remembered is not None:
                return remembered
            if active:
                LOGGER.warning(
                    "Ignoring invalid active location memory label=%s",
                    active.get("label"),
                )
            if active and not remembered:
                return ClarificationRequest(
                    question="I could not safely reuse the remembered location. Which location should I use?",
                    reason="Remembered location is missing valid coordinates.",
                    missing_fields=["location"],
                )
            return ClarificationRequest(
                question="Which location should I use?",
                reason="No resolvable location signal found.",
                missing_fields=["location"],
            )

        coordinate_signals = [
            signal
            for signal in location_signals
            if signal.signal_type == "coordinates"
            and self._valid_coordinates(signal.latitude, signal.longitude)
        ]
        if coordinate_signals:
            if not self._same_coordinate_signals(coordinate_signals):
                return self.build_ambiguity_question(
                    coordinate_signals,
                    reason="Multiple coordinate targets were provided.",
                )
            resolved = await self._resolve_signal(coordinate_signals[0])
            if isinstance(resolved, ResolvedLocation):
                return resolved
            return ClarificationRequest(
                question="I could not use those coordinates. Which location should I use?",
                reason="The explicit coordinate target could not be resolved.",
                missing_fields=["location"],
            )

        # A deictic expression such as "there" points at conversation state; it
        # is never a competing geographic target when an explicit place is
        # present.  If it is the only signal, reuse the active resolved object
        # instead of sending the pronoun to the geocoder.
        explicit_signals = [
            signal
            for signal in location_signals
            if signal.signal_type not in {"coordinates", *self.DEICTIC_SIGNAL_TYPES}
            and signal.raw_value.strip()
        ]
        if not explicit_signals:
            active = json_object(memory_snapshot.get("active_location"))
            remembered = self._location_from_memory(active)
            if remembered is not None:
                return remembered
            return ClarificationRequest(
                question="I could not resolve that location. Can you provide a city or coordinates?",
                reason="Only a contextual location reference was provided and no valid active location exists.",
                missing_fields=["location"],
            )

        if len(explicit_signals) == 1:
            macro = find_macro_region(
                explicit_signals[0].normalized_value or explicit_signals[0].raw_value
            )
            if macro is not None:
                return macro

        centre_city = await self._resolve_centre_phrase(
            explicit_signals, memory_snapshot
        )
        if centre_city is not None:
            return centre_city
        has_deictic = self._has_deictic_signal(location_signals)
        parents = self._memory_parent_signals(
            memory_snapshot, explicit_signals, has_deictic_signal=has_deictic
        )
        ambiguous_parents = self._memory_parent_signals(
            memory_snapshot,
            explicit_signals,
            has_deictic_signal=has_deictic,
            include_ambiguous=True,
        )
        if len(ambiguous_parents) == len(parents):
            return await self._resolve_explicit_signals(explicit_signals, parents)

        # Ambiguous names (a street, an address) are geocoded without the
        # remembered parent first; the parent is only a fallback, and a
        # materially different second reading is put to the user.
        bare = await self._resolve_explicit_signals(explicit_signals, parents)
        with_parent = await self._resolve_explicit_signals(
            explicit_signals, ambiguous_parents
        )
        if not isinstance(bare, ResolvedLocation):
            return with_parent if isinstance(with_parent, ResolvedLocation) else bare
        if isinstance(with_parent, ResolvedLocation) and not self._within_degrees(
            bare, with_parent, self.AMBIGUOUS_PARENT_MAX_SEPARATION_DEGREES
        ):
            return ClarificationRequest(
                question=(f"Do you mean {bare.label} or {with_parent.label}?"),
                reason="The name resolves to different places with and without the previous location.",
                missing_fields=["location"],
                options=[bare.label, with_parent.label],
            )
        return bare

    # -------------------------------------------------------------------------
    def _centre_phrase_city(self, signal: LocationSignal) -> str | None:
        """Return the city named around a centre phrase ("" if none), else None."""

        if self.SPECIFICITY_BY_SIGNAL_TYPE.get(signal.signal_type, 0) < 4:
            return None
        # Tool queries arrive as "<place>, <city>, <country>": only the first
        # component carries the centre phrase; a later one names the city.
        components = [
            part.strip()
            for part in (signal.normalized_value or signal.raw_value).split(",")
        ]
        tokens = components[0].split()
        words = [token.casefold() for token in tokens]
        for phrase in self.CENTRE_PHRASES:
            width = len(phrase)
            for start in range(len(words) - width + 1):
                if tuple(words[start : start + width]) != phrase:
                    continue
                rest = [
                    token
                    for token in (*tokens[:start], *tokens[start + width :])
                    if token.casefold() not in self.CENTRE_FILLER_WORDS
                ]
                if not rest and len(components) > 1:
                    return components[1]
                return " ".join(rest)
        return None

    # -------------------------------------------------------------------------
    async def _resolve_centre_phrase(
        self,
        explicit_signals: Sequence[LocationSignal],
        memory_snapshot: dict[str, Any],
    ) -> ResolvedLocation | ClarificationRequest | None:
        """Resolve a lone "city centre" target to the city itself."""

        if len(explicit_signals) != 1:
            return None
        signal = explicit_signals[0]
        city_name = self._centre_phrase_city(signal)
        if city_name is None:
            return None
        active = json_object(memory_snapshot.get("active_location"))
        if not city_name:
            city_name = str(active.get("city") or "").strip()
            if not city_name and self._normalize_text(
                str(active.get("location_type") or "")
            ) in {"city", "municipality"}:
                city_name = str(active.get("label") or "").split(",")[0].strip()
            if not city_name:
                return None
            if self._normalize_text(str(active.get("location_type") or "")) in {
                "city",
                "municipality",
            }:
                remembered = self._location_from_memory(active)
                if remembered is not None:
                    return remembered
        city_signal = LocationSignal(
            signal_type="city",
            raw_value=city_name,
            normalized_value=city_name,
            confidence=signal.confidence,
            source=signal.source,
        )
        return await self._resolve_explicit_signals([city_signal], [])

    # -------------------------------------------------------------------------
    def _has_deictic_signal(self, signals: Sequence[LocationSignal]) -> bool:
        return any(
            signal.signal_type in self.DEICTIC_SIGNAL_TYPES for signal in signals
        )

    # -------------------------------------------------------------------------
    def _within_degrees(
        self, left: ResolvedLocation, right: ResolvedLocation, limit: float
    ) -> bool:
        return (
            abs(float(left.latitude) - float(right.latitude)) <= limit
            and abs(float(left.longitude) - float(right.longitude)) <= limit
        )

    # -------------------------------------------------------------------------
    async def _resolve_explicit_signals(
        self,
        explicit_signals: list[LocationSignal],
        memory_parents: Sequence[LocationSignal],
    ) -> ResolvedLocation | ClarificationRequest:
        context_signals = [*explicit_signals, *memory_parents]
        highest_specificity = max(
            self.SPECIFICITY_BY_SIGNAL_TYPE.get(signal.signal_type, 0)
            for signal in context_signals
        )
        target_signals = [
            signal
            for signal in context_signals
            if self.SPECIFICITY_BY_SIGNAL_TYPE.get(signal.signal_type, 0)
            == highest_specificity
        ]
        target_signals = self._dedupe_signals(target_signals)
        if len(target_signals) > 1:
            related = await self._resolve_same_level_relationship(target_signals)
            if related is not None:
                return related
            return self.build_ambiguity_question(
                target_signals,
                reason="Multiple same-level location targets were provided.",
            )

        target = target_signals[0]
        parent_signals = [signal for signal in context_signals if signal is not target]
        if self._has_conflicting_parent_signals(parent_signals):
            return self.build_ambiguity_question(
                parent_signals,
                reason="The location includes conflicting parent regions or countries.",
            )

        resolved = await self._resolve_signal(target, context_signals=parent_signals)
        if isinstance(resolved, (ResolvedLocation, ClarificationRequest)):
            return resolved

        return ClarificationRequest(
            question=(
                f"I could not safely resolve {target.normalized_value or target.raw_value}. "
                "Can you provide a city, country, or coordinates?"
            ),
            reason=NO_CANDIDATE_REASON,
            missing_fields=["location"],
        )

    # -------------------------------------------------------------------------
    async def resolve_location_targets(
        self,
        location_signals: list[LocationSignal],
        memory_snapshot: dict[str, Any],
    ) -> dict[str, ResolvedLocation] | ClarificationRequest:
        """Resolve independent same-level targets without collapsing them.

        A single-target request returns a clarification for two same-level
        places. Comparisons and combined map requests use a bounded multi-target
        form instead: the most specific level is treated
        as the target level, each target is geocoded once, and lower-specificity
        signals remain parent context.  A hierarchical request such as
        ``EUR in Rome`` therefore still returns one target, while ``Paris and
        London`` returns two resolved locations.
        """

        explicit = [
            signal
            for signal in location_signals
            if signal.signal_type not in {"coordinates", *self.DEICTIC_SIGNAL_TYPES}
            and signal.raw_value.strip()
        ]
        if not explicit:
            result = await self.resolve_location_signals(
                location_signals,
                memory_snapshot,
            )
            if isinstance(result, ResolvedLocation):
                return {self._normalize_text(result.label): result}
            return result

        context_signals = [
            *explicit,
            *self._memory_parent_signals(
                memory_snapshot,
                explicit,
                has_deictic_signal=self._has_deictic_signal(location_signals),
            ),
        ]
        highest = max(
            self.SPECIFICITY_BY_SIGNAL_TYPE.get(signal.signal_type, 0)
            for signal in context_signals
        )
        target_signals = self._dedupe_signals(
            [
                signal
                for signal in context_signals
                if self.SPECIFICITY_BY_SIGNAL_TYPE.get(signal.signal_type, 0) == highest
            ]
        )
        if len(target_signals) <= 1:
            result = await self.resolve_location_signals(
                location_signals,
                memory_snapshot,
            )
            if isinstance(result, ResolvedLocation):
                key = self._normalize_text(
                    (target_signals[0].normalized_value or target_signals[0].raw_value)
                    if target_signals
                    else result.label
                )
                return {key: result}
            return result

        resolved: dict[str, ResolvedLocation] = {}
        parent_signals = [
            signal
            for signal in context_signals
            if self.SPECIFICITY_BY_SIGNAL_TYPE.get(signal.signal_type, 0) < highest
        ]
        for target in target_signals:
            candidate = await self._resolve_signal(
                target,
                context_signals=parent_signals,
            )
            if isinstance(candidate, ClarificationRequest):
                return candidate
            if candidate is None:
                return ClarificationRequest(
                    question=(
                        f"Which {target.signal_type} do you mean by "
                        f"{target.normalized_value or target.raw_value}?"
                    ),
                    reason="A requested peer target could not be resolved.",
                    missing_fields=["location"],
                )
            resolved[
                self._normalize_text(target.normalized_value or target.raw_value)
            ] = candidate
        return resolved

    # -------------------------------------------------------------------------
    async def _resolve_same_level_relationship(
        self, signals: Sequence[LocationSignal]
    ) -> ResolvedLocation | ClarificationRequest | None:
        """Try a bounded parent/child interpretation for model-level conflicts.

        Correctly typed signals never reach this method for normal hierarchy
        requests.  It exists for model output such as ``EUR, Rome`` where both
        entities were labelled as cities.  Text-authored/unit-test conflicts
        remain ambiguous without evidence; a model-provided relationship signal
        is probed at most three times and only one surviving candidate is
        accepted.
        """

        candidates = list(signals)[: self.MAX_RELATIONSHIP_PROBES]
        if len(candidates) < 2 or not any(
            item.source == "model" for item in candidates
        ):
            return None
        resolved: list[ResolvedLocation] = []
        for candidate in candidates:
            context = [item for item in candidates if item is not candidate]
            result = await self._resolve_signal(
                candidate,
                context_signals=context,
                allow_related_type=True,
            )
            if isinstance(result, ResolvedLocation):
                resolved.append(result)
        if len(resolved) == 1:
            return resolved[0]
        if len(resolved) > 1:
            first = resolved[0]
            if all(self._same_resolved_location(first, item) for item in resolved[1:]):
                return first
        return None

    # -------------------------------------------------------------------------
    def score_location_matches(
        self, location_signals: Sequence[LocationSignal]
    ) -> list[LocationSignal]:
        return sorted(
            location_signals,
            key=lambda item: (
                self.SPECIFICITY_BY_SIGNAL_TYPE.get(item.signal_type, 0),
                item.confidence,
            ),
            reverse=True,
        )

    # -------------------------------------------------------------------------
    def _dedupe_signals(
        self, signals: Sequence[LocationSignal]
    ) -> list[LocationSignal]:
        seen: set[tuple[str, str]] = set()
        result: list[LocationSignal] = []
        for signal in signals:
            value = self._normalize_text(signal.normalized_value or signal.raw_value)
            key = (signal.signal_type, value)
            if not value or key in seen:
                continue
            seen.add(key)
            result.append(signal)
        return result

    # -------------------------------------------------------------------------
    def _classify_place_reference(
        self,
        signal: LocationSignal,
        explicit_signals: Sequence[LocationSignal],
        active: dict[str, Any],
        has_deictic_signal: bool,
    ) -> str:
        """Classify a finer place signal against the conversation's active place.

        previous-reference: deictic wording ("there", "in this city") or a
            generic feature noun without a proper name ("the city centre").
        explicit-parent: the user named the parent ("the Colosseum in Rome").
        independent: a proper-named place with no reference to earlier context.
            This includes districts, so "Shibuya" never inherits the previous
            city even when the active place is Tokyo.
        ambiguous: street-like or address-like names that exist in many cities.
        """

        text = self._normalize_text(
            f"{signal.raw_value} {signal.normalized_value or ''}"
        )
        if has_deictic_signal or self.REFERENCE_CUE_PATTERN.search(text):
            return "previous-reference"
        active_names = [
            self._normalize_text(str(active.get(key) or ""))
            for key in ("city", "country")
        ]
        names_active_parent = any(
            name and self._contains_location_text(text, name) for name in active_names
        )
        coarser_signal = any(
            0 < self.SPECIFICITY_BY_SIGNAL_TYPE.get(item.signal_type, 0) < 4
            for item in explicit_signals
        )
        if (
            "," in signal.raw_value
            or self.EXPLICIT_PARENT_PATTERN.search(text)
            or names_active_parent
            or coarser_signal
        ):
            return "explicit-parent"
        words = [
            word for word in text.split() if word not in self.REFERENCE_FILLER_WORDS
        ]
        if words and all(word in self.GENERIC_FEATURE_WORDS for word in words):
            return "previous-reference"
        if signal.signal_type in self.AMBIGUOUS_SIGNAL_TYPES:
            return "ambiguous"
        return "independent"

    # -------------------------------------------------------------------------
    def _memory_parent_signals(
        self,
        memory_snapshot: dict[str, Any],
        explicit_signals: Sequence[LocationSignal],
        *,
        has_deictic_signal: bool = False,
        include_ambiguous: bool = False,
    ) -> list[LocationSignal]:
        """Use the active resolved place only as context for a finer target.

        Parents are inherited only when every finest-level signal is a
        previous-reference (or, with ``include_ambiguous``, an ambiguous one).
        """

        active = json_object(memory_snapshot.get("active_location"))
        if not active:
            return []
        active_type = self._normalize_text(str(active.get("location_type") or ""))
        active_specificity = self.SPECIFICITY_BY_SIGNAL_TYPE.get(active_type, 0)
        target_specificity = max(
            self.SPECIFICITY_BY_SIGNAL_TYPE.get(signal.signal_type, 0)
            for signal in explicit_signals
        )
        if target_specificity <= active_specificity:
            return []
        allowed = {"previous-reference"}
        if include_ambiguous:
            allowed.add("ambiguous")
        if any(
            self._classify_place_reference(
                signal, explicit_signals, active, has_deictic_signal
            )
            not in allowed
            for signal in explicit_signals
            if self.SPECIFICITY_BY_SIGNAL_TYPE.get(signal.signal_type, 0)
            == target_specificity
        ):
            return []

        explicit_types = {signal.signal_type for signal in explicit_signals}
        inherited: list[LocationSignal] = []
        active_city = str(active.get("city") or "").strip()
        active_country = str(active.get("country") or "").strip()
        target_is_finer_place = (
            target_specificity >= self.SPECIFICITY_BY_SIGNAL_TYPE["neighborhood"]
        )
        if (
            target_is_finer_place
            and active_city
            and not explicit_types.intersection(
                {"city", "municipality", "town", "village"}
            )
        ):
            inherited.append(
                LocationSignal(
                    signal_type="city",
                    raw_value=active_city,
                    normalized_value=active_city,
                    confidence=self._bounded_confidence(active.get("confidence"), 0.85),
                    source="memory",
                )
            )
        inherited_city = any(signal.signal_type == "city" for signal in inherited)
        if inherited_city and active_country and "country" not in explicit_types:
            inherited.append(
                LocationSignal(
                    signal_type="country",
                    raw_value=active_country,
                    normalized_value=active_country,
                    confidence=self._bounded_confidence(active.get("confidence"), 0.85),
                    source="memory",
                )
            )
        return inherited

    # -------------------------------------------------------------------------
    def _has_conflicting_parent_signals(
        self, signals: Sequence[LocationSignal]
    ) -> bool:
        by_specificity: dict[int, set[str]] = {}
        for signal in signals:
            specificity = self.SPECIFICITY_BY_SIGNAL_TYPE.get(signal.signal_type, 0)
            value = self._canonical_context_value(
                signal.signal_type,
                signal.normalized_value or signal.raw_value,
            )
            if not value:
                continue
            by_specificity.setdefault(specificity, set()).add(value)
        return any(len(values) > 1 for values in by_specificity.values())

    # -------------------------------------------------------------------------
    def _same_coordinate_signals(self, signals: Sequence[LocationSignal]) -> bool:
        if not signals:
            return True
        first = signals[0]
        return all(self._same_resolved_point(first, signal) for signal in signals[1:])

    # -------------------------------------------------------------------------
    def _same_resolved_point(self, left: LocationSignal, right: LocationSignal) -> bool:
        if any(
            value is None
            for value in (
                left.latitude,
                left.longitude,
                right.latitude,
                right.longitude,
            )
        ):
            return False
        left_latitude = left.latitude
        left_longitude = left.longitude
        right_latitude = right.latitude
        right_longitude = right.longitude
        assert left_latitude is not None and left_longitude is not None
        assert right_latitude is not None and right_longitude is not None
        return (
            abs(float(left_latitude) - float(right_latitude)) < 0.01
            and abs(float(left_longitude) - float(right_longitude)) < 0.01
        )

    # -------------------------------------------------------------------------
    def _same_resolved_location(
        self, left: ResolvedLocation, right: ResolvedLocation
    ) -> bool:
        return (
            abs(float(left.latitude) - float(right.latitude)) < 0.01
            and abs(float(left.longitude) - float(right.longitude)) < 0.01
        )

    # -------------------------------------------------------------------------
    async def _resolve_signal(
        self,
        signal: LocationSignal,
        *,
        context_signals: Sequence[LocationSignal] = (),
        allow_related_type: bool = False,
    ) -> ResolvedLocation | ClarificationRequest | None:
        signal_latitude = signal.latitude
        signal_longitude = signal.longitude
        # Coordinates attached to a named entity are only a model hint. The
        # explicit ``coordinates`` signal is the only form
        # that can bypass geocoding; otherwise we would accept an unverified
        # point and lose the entity's parent hierarchy (for example, EUR in
        # Rome).
        if signal.signal_type == "coordinates" and self._valid_coordinates(
            signal_latitude, signal_longitude
        ):
            assert signal_latitude is not None and signal_longitude is not None
            return ResolvedLocation(
                label=signal.raw_value or signal.normalized_value or "Coordinates",
                latitude=float(signal_latitude),
                longitude=float(signal_longitude),
                source=signal.source,
                confidence=signal.confidence,
                location_type=signal.signal_type,
                hierarchy=LocationHierarchy(
                    target=self._hierarchy_entry(signal),
                    parents=[],
                ),
            )
        raw_target = signal.raw_value.strip() or (signal.normalized_value or "").strip()
        target_value = (signal.normalized_value or signal.raw_value).strip()
        country = self._context_value(context_signals, {"country"})
        city = self._context_value(
            context_signals, {"city", "municipality", "town", "village"}
        )
        regional_values = self._context_values(
            context_signals,
            {"region", "state", "province", "county"},
        )
        address = target_value
        if regional_values and signal.signal_type != "country":
            components = [
                part.strip() for part in target_value.split(",") if part.strip()
            ]
            seen = {self._normalize_text(part) for part in components}
            for region in regional_values:
                for part in region.split(","):
                    part = part.strip()
                    normalized = self._normalize_text(part)
                    if normalized and normalized not in seen:
                        components.append(part)
                        seen.add(normalized)
            address = ", ".join(components)
        if signal.signal_type == "country":
            country = None
            city = None
            address = target_value
        expected_location_type = None if allow_related_type else signal.signal_type
        geocoded = await self.nominatim_service.extract_coordinates(
            address=address,
            city=(
                city
                if signal.signal_type
                in {
                    "address",
                    "airport",
                    "feature",
                    "landmark",
                    "poi",
                    "river",
                    "road",
                    "street",
                    "station",
                    "neighborhood",
                    "district",
                }
                or (allow_related_type and city)
                else None
            ),
            country_name=country,
            country_code=None,
            expected_location_type=expected_location_type,
        )
        geocoded = json_object(geocoded)
        if not geocoded:
            return None
        ambiguous_candidates = geocoded.get("ambiguous_candidates")
        if isinstance(ambiguous_candidates, list):
            options = [
                str(json_object(item).get("display_name") or "").strip()
                for item in cast(list[object], ambiguous_candidates)
                if json_object(item).get("display_name")
            ]
            if len(options) > 1:
                return ClarificationRequest(
                    question=f"Which location do you mean: {', '.join(options)}?",
                    reason="The geocoder returned multiple same-level candidates with similar confidence.",
                    missing_fields=["location"],
                    options=options
                    if len(options) <= CLARIFICATION_MAX_OPTIONS
                    else [],
                )
        if not self._candidate_matches_target(
            geocoded,
            signal=signal,
            context_signals=context_signals,
            allow_related_type=allow_related_type,
        ):
            LOGGER.warning(
                "Rejecting geocoder candidate that does not match target=%s type=%s display=%s",
                raw_target,
                geocoded.get("selected_result_type"),
                geocoded.get("display_name"),
            )
            return None
        latitude = self._number(geocoded.get("lat"))
        longitude = self._number(geocoded.get("lon"))
        if not self._valid_coordinates(latitude, longitude):
            return None
        assert latitude is not None and longitude is not None
        bbox = self._valid_bbox(geocoded.get("bbox"))
        if (
            bbox is not None
            and signal.signal_type in {"city", "municipality"}
            and self._city_subdivision_candidate(geocoded)
        ):
            half_span = self.CITY_SUBDIVISION_MAX_HALF_SPAN_DEGREES
            bbox = [
                max(bbox[0], longitude - half_span),
                max(bbox[1], latitude - half_span),
                min(bbox[2], longitude + half_span),
                min(bbox[3], latitude + half_span),
            ]
        geocoder_type = self._normalize_text(
            str(geocoded.get("selected_result_type") or "")
        )
        resolved_type = geocoder_type or None
        if signal.signal_type in {"district", "neighborhood"} and (
            geocoder_type in self.DISTRICT_RESULT_TYPES
            or self._normalize_text(str(geocoded.get("selected_address_type") or ""))
            in self.DISTRICT_ADDRESS_TYPES
        ):
            resolved_type = signal.signal_type
        elif allow_related_type and (
            geocoder_type in self.DISTRICT_RESULT_TYPES
            or self._normalize_text(str(geocoded.get("selected_address_type") or ""))
            in self.DISTRICT_ADDRESS_TYPES
        ):
            resolved_type = "district"
        if (
            signal.signal_type in {"city", "municipality"}
            and geocoder_type in self.ADMINISTRATIVE_RESULT_TYPES
            and (
                self._address_component(
                    geocoded, "city", "town", "village", "municipality"
                )
                or self._contains_location_text(
                    self._normalize_text(str(geocoded.get("display_name") or "")),
                    self._normalize_text(signal.normalized_value or signal.raw_value),
                )
            )
        ):
            # A city boundary may be returned as an administrative object. The
            # validated locality in its address details preserves the explicit
            # target granularity for viewport policy and telemetry.
            resolved_type = signal.signal_type
        elif (
            signal.signal_type == "country"
            and geocoder_type
            in {
                "administrative",
                "region",
                "state",
                "province",
                "county",
            }
            and self._verified_country_administrative_candidate(geocoded, signal)
        ):
            # Nominatim may return a country boundary as an administrative
            # object. Preserve the requested country granularity only when the
            # candidate carries matching country name and ISO evidence.
            resolved_type = "country"
        label = str(geocoded.get("display_name") or signal.raw_value).strip()
        if (
            signal.signal_type in {"city", "municipality"}
            and resolved_type == signal.signal_type
        ):
            locality = self._address_component(
                geocoded, "city", "town", "village", "municipality"
            )
            if locality:
                locality_key = self._normalize_text(locality)
                duplicate_locality = (
                    sum(
                        self._normalize_text(part) == locality_key
                        for part in label.split(",")
                    )
                    > 1
                )
                if duplicate_locality:
                    components = (
                        locality,
                        self._address_component(
                            geocoded, "state", "region", "province"
                        ),
                        self._address_component(geocoded, "country"),
                    )
                    canonical_parts: list[str] = []
                    seen_parts: set[str] = set()
                    for component in components:
                        value = str(component or "").strip()
                        key = self._normalize_text(value)
                        if value and key not in seen_parts:
                            canonical_parts.append(value)
                            seen_parts.add(key)
                    if len(canonical_parts) > 1:
                        label = ", ".join(canonical_parts)

        hierarchy = self._build_hierarchy(
            signal=signal,
            context_signals=context_signals,
            geocoded=geocoded,
            canonical_label=label,
        )
        try:
            return ResolvedLocation(
                label=label,
                latitude=latitude,
                longitude=longitude,
                source="geocoder",
                confidence=self._bounded_confidence(
                    geocoded.get("confidence"), signal.confidence
                ),
                location_type=resolved_type,
                location_class=str(geocoded.get("selected_result_class") or "") or None,
                country=self._address_component(geocoded, "country"),
                city=self._address_component(
                    geocoded, "city", "town", "village", "municipality"
                ),
                address=self._address_component(
                    geocoded, "house_number", "road", "pedestrian"
                ),
                bbox=bbox,
                bbox_source=str(geocoded.get("bbox_source") or "") or None,
                wikidata_id=str(geocoded.get("wikidata_id") or "") or None,
                provenance=self._provenance_from_geocoded(geocoded),
                hierarchy=hierarchy,
            )
        except TypeError, ValueError:
            return None

    # -------------------------------------------------------------------------
    def _city_subdivision_candidate(self, candidate: dict[str, Any]) -> bool:
        """Whether a state-level candidate is a single-city subdivision."""

        address_type = self._normalize_text(
            str(candidate.get("selected_address_type") or "")
        )
        namedetails = json_object(candidate.get("namedetails"))
        return (
            address_type in {"state", "region", "province"}
            and str(namedetails.get("ISO3166-2") or "").strip().lower()
            in self.CITY_SUBDIVISION_CODES
        )

    # -------------------------------------------------------------------------
    def _candidate_matches_target(
        self,
        candidate: dict[str, Any],
        *,
        signal: LocationSignal,
        context_signals: Sequence[LocationSignal],
        allow_related_type: bool = False,
    ) -> bool:
        # Keep the extracted span for validation.  Canonical model text is
        # used only to form the geocoder query in _resolve_signal; this avoids
        # accepting a candidate solely because a model rewrote its parentage.
        raw_target = str(signal.raw_value or signal.normalized_value or "").strip()
        target = self._normalize_text(raw_target)
        target_components = tuple(
            self._normalize_text(component)
            for component in re.split(r"[,;]", raw_target)
            if self._normalize_text(component)
        )
        display = self._normalize_text(str(candidate.get("display_name") or ""))
        address = json_object(candidate.get("address"))
        namedetails = json_object(candidate.get("namedetails"))
        candidate_parent_values = tuple(
            str(address.get(key) or "")
            for key in ("state", "region", "province", "county", "country")
            if str(address.get(key) or "").strip()
        )
        structured = self._normalize_text(
            " ".join(
                [
                    *(str(value) for value in address.values()),
                    *(str(value) for value in namedetails.values()),
                ]
            )
        )
        candidate_text = f"{display} {structured}".strip()
        if not target or not self._target_matches_candidate(
            candidate_text,
            target,
            signal.signal_type,
            target_components=target_components,
            candidate_parent_values=candidate_parent_values,
            candidate_country=str(
                address.get("country") or address.get("country_name") or ""
            ),
            candidate_country_code=str(address.get("country_code") or ""),
            allow_related_type=allow_related_type,
        ):
            return False

        result_type = self._normalize_text(
            str(candidate.get("selected_result_type") or "")
        )
        result_class = self._normalize_text(
            str(candidate.get("selected_result_class") or "")
        )
        address_type = self._normalize_text(
            str(candidate.get("selected_address_type") or "")
        )
        if allow_related_type:
            # A same-level probe is deliberately permissive about result type;
            # the target text and parent components still have to match.  This
            # is what lets a model-labelled city be discovered as a district.
            pass
        elif signal.signal_type == "country":
            if (
                result_type
                and result_type != "country"
                and not self._verified_country_administrative_candidate(
                    candidate, signal
                )
            ):
                return False
        elif signal.signal_type in {"city", "municipality"}:
            if not self._city_subdivision_candidate(candidate) and address_type in {
                "country",
                "state",
                "region",
                "county",
                "province",
            }:
                return False
            candidate_city = self._normalize_text(
                str(
                    address.get("city")
                    or address.get("town")
                    or address.get("village")
                    or address.get("municipality")
                    or ""
                )
            )
            if result_type in self.ADMINISTRATIVE_RESULT_TYPES and (
                (
                    not candidate_city
                    and not self._contains_location_text(candidate_text, target)
                )
                or (
                    candidate_city
                    and not (
                        self._contains_location_text(target, candidate_city)
                        or self._contains_location_text(candidate_text, target)
                        or self._matches_hierarchical_administrative_target(
                            candidate_text,
                            target_components,
                            candidate_parent_values,
                        )
                    )
                )
            ):
                return False
            if result_class in {"administrative", "boundary"} and result_type in {
                "country",
                "state",
                "region",
                "county",
                "province",
            }:
                return False
        elif signal.signal_type in {"neighborhood", "district"}:
            if not self._is_district_candidate(
                candidate,
                target=target,
                candidate_text=candidate_text,
            ):
                return False
        elif signal.signal_type in {
            "address",
            "airport",
            "feature",
            "landmark",
            "poi",
            "river",
            "road",
            "street",
            "station",
        }:
            if result_type in self.ADMINISTRATIVE_RESULT_TYPES:
                return False
            if result_type in self.CITY_RESULT_TYPES:
                return False
            if result_class in {"administrative", "boundary"}:
                return False
        elif signal.signal_type in {
            "region",
            "state",
            "province",
            "county",
            "administrative_geometry",
        }:
            if result_type and result_type not in {
                "region",
                "state",
                "province",
                "county",
                "administrative",
            }:
                return False

        for context in context_signals:
            expected = self._normalize_text(
                context.normalized_value or context.raw_value
            )
            if not expected:
                continue
            if context.signal_type == "country":
                actual = self._normalize_text(
                    str(address.get("country") or address.get("country_name") or "")
                )
                code = self._normalize_text(str(address.get("country_code") or ""))
                if actual and not self._context_matches(actual, expected, country=True):
                    return False
                if not actual and not self._context_matches(
                    display, expected, country=True
                ):
                    return False
                if code and not self._country_codes(expected).intersection({code}):
                    return False
            elif context.signal_type in {"neighborhood", "district"}:
                actual = self._normalize_text(
                    str(
                        next(
                            (
                                address.get(key)
                                for key in (
                                    "neighbourhood",
                                    "neighborhood",
                                    "suburb",
                                    "quarter",
                                    "city_district",
                                    "district",
                                    "borough",
                                    "locality",
                                )
                                if address.get(key)
                            ),
                            "",
                        )
                    )
                )
                if actual and not self._context_matches(actual, expected):
                    return False
                if not actual and not self._context_matches(display, expected):
                    return False
            elif context.signal_type in {"city", "municipality"}:
                actual = self._normalize_text(
                    str(
                        address.get("city")
                        or address.get("town")
                        or address.get("village")
                        or address.get("municipality")
                        or ""
                    )
                )
                if actual and not self._context_matches(actual, expected):
                    return False
                if not actual and not self._context_matches(display, expected):
                    return False
            elif context.signal_type in {"region", "state", "province", "county"}:
                actual = self._normalize_text(
                    str(
                        address.get("state")
                        or address.get("region")
                        or address.get("province")
                        or address.get("county")
                        or ""
                    )
                )
                if actual and not self._context_matches(actual, expected):
                    return False
                if not actual and not self._context_matches(display, expected):
                    return False
        return True

    # -------------------------------------------------------------------------
    def _verified_country_administrative_candidate(
        self, candidate: dict[str, Any], signal: LocationSignal
    ) -> bool:
        target = self._normalize_text(signal.raw_value or signal.normalized_value or "")
        target_aliases = self._country_aliases(target)
        target_codes = self._country_codes(target)
        address = json_object(candidate.get("address"))
        namedetails = json_object(candidate.get("namedetails"))
        actual_country = self._normalize_text(
            str(address.get("country") or address.get("country_name") or "")
        )
        actual_code = self._normalize_text(str(address.get("country_code") or ""))
        display = self._normalize_text(str(candidate.get("display_name") or ""))
        if not actual_code or actual_code not in target_codes:
            return False
        candidate_name = self._normalize_text(str(candidate.get("name") or ""))
        display_head = display.split(",", 1)[0].strip() if display else ""
        if not ({candidate_name, display_head} & target_aliases):
            # A subordinate administrative result such as
            # ``Ile-de-France, France`` carries the requested country in its
            # address, but its own name is not the requested country.
            return False
        actual_names = self._country_aliases(actual_country)
        if actual_country and actual_names.intersection(target_aliases):
            return True
        localized_names = {
            self._normalize_text(str(value))
            for key, value in namedetails.items()
            if str(key).casefold().startswith("name") and str(value).strip()
        }
        return bool(localized_names.intersection(target_aliases)) or (
            bool(target) and self._contains_location_text(display, target)
        )

    # -------------------------------------------------------------------------
    def _target_matches_candidate(
        self,
        candidate_text: str,
        target: str,
        signal_type: str,
        *,
        target_components: Sequence[str] = (),
        candidate_parent_values: Sequence[str] = (),
        candidate_country: str = "",
        candidate_country_code: str = "",
        allow_related_type: bool = False,
    ) -> bool:
        """Match names while allowing a generic role word around the name.

        Geocoders commonly index a named facility as ``European Space Agency``
        while an extraction model describes it as ``European Space Agency
        site``.  The full target remains the first and preferred match; the
        reduced form is only allowed for specific named targets and never for
        a country, administrative parent, or acronym-only child feature.
        """

        if len(target_components) > 1:
            explicit_country = self._known_country_aliases(target_components[-1])
            country_key = self._normalize_text(candidate_country)
            # "Rome, Georgia" names a US state when the candidate sits inside
            # one; only a trailing component that is not a sub-national parent
            # of the candidate is read as an explicit country.
            names_candidate_parent = any(
                self._normalize_text(value) == target_components[-1]
                for value in candidate_parent_values
                if self._normalize_text(value) != country_key
            )
            if explicit_country and not names_candidate_parent:
                actual_country = self._known_country_aliases(candidate_country)
                expected_codes = self._country_codes(target_components[-1])
                actual_code = self._normalize_text(candidate_country_code)
                country_matches = bool(explicit_country.intersection(actual_country))
                code_matches = bool(expected_codes and actual_code in expected_codes)
                if not country_matches and not code_matches:
                    return False

        if signal_type == "country" and any(
            self._contains_location_text(candidate_text, alias)
            for alias in self._country_aliases(target)
        ):
            return True
        if self._contains_location_text(candidate_text, target):
            return True
        target_without_country = self._strip_country_suffix(target)
        if target_without_country and self._contains_location_text(
            candidate_text, target_without_country
        ):
            return True
        if signal_type in {
            "city",
            "municipality",
            "administrative_geometry",
        } and self._matches_hierarchical_administrative_target(
            candidate_text, target_components, candidate_parent_values
        ):
            return True
        if (
            signal_type
            not in {
                "address",
                "airport",
                "feature",
                "landmark",
                "poi",
                "river",
                "road",
                "street",
                "station",
                "neighborhood",
                "district",
            }
            and not allow_related_type
        ):
            return False
        target_tokens = re.findall(r"[a-z0-9]+", target.casefold())
        core_tokens = [
            token
            for token in target_tokens
            if token not in self.GENERIC_TARGET_DESCRIPTORS
        ]
        if not core_tokens:
            return False
        if self._contains_location_text(candidate_text, " ".join(core_tokens)):
            return True
        return False

    # -------------------------------------------------------------------------
    def _matches_hierarchical_administrative_target(
        self,
        candidate_text: str,
        target_components: Sequence[str],
        candidate_parent_values: Sequence[str],
    ) -> bool:
        """Match qualified administrative names across localized labels.

        Nominatim is queried in English but retains alternate names in
        ``namedetails``.  Keep the exact component match as the default and
        allow one long, high-similarity component to cover a translated or
        lightly misspelled administrative parent such as Lombardia/Lombardy.
        """

        components = [
            self._normalize_text(component) for component in target_components
        ]
        components = [component for component in components if component]
        if len(components) < 2:
            return False

        candidate_tokens = set(re.findall(r"[a-z0-9]+", candidate_text.casefold()))
        if not candidate_tokens:
            return False
        parent_tokens = [
            set(re.findall(r"[a-z0-9]+", self._normalize_text(value)))
            for value in candidate_parent_values
        ]

        exact_matches = 0
        fuzzy_matches = 0
        for index, component in enumerate(components):
            aliases = (
                self._country_aliases(component)
                if index == len(components) - 1
                else {component}
            )
            if any(
                self._contains_location_text(candidate_text, alias) for alias in aliases
            ):
                exact_matches += 1
                continue
            if index > 0 and any(
                len(token) >= 5 and token in value_tokens
                for token in re.findall(r"[a-z0-9]+", component)
                for value_tokens in parent_tokens
            ):
                exact_matches += 1
                continue
            if len(component) < 6 or not any(
                SequenceMatcher(None, component, candidate_token).ratio() >= 0.8
                for candidate_token in candidate_tokens
            ):
                return False
            fuzzy_matches += 1

        return exact_matches >= len(components) - 1 and fuzzy_matches <= 1

    # -------------------------------------------------------------------------
    def _is_district_candidate(
        self,
        candidate: dict[str, Any],
        *,
        target: str,
        candidate_text: str,
    ) -> bool:
        result_type = self._normalize_text(
            str(candidate.get("selected_result_type") or "")
        )
        address_type = self._normalize_text(
            str(candidate.get("selected_address_type") or "")
        )
        address = json_object(candidate.get("address"))
        has_named_child = any(
            self._contains_location_text(
                self._normalize_text(str(address.get(key) or "")), target
            )
            for key in (
                "neighbourhood",
                "neighborhood",
                "suburb",
                "quarter",
                "city_district",
                "district",
                "borough",
                "locality",
            )
        )
        if (
            result_type in self.DISTRICT_RESULT_TYPES
            or address_type in self.DISTRICT_ADDRESS_TYPES
        ):
            return True
        if has_named_child:
            return result_type in {"administrative", "boundary"}
        # Boundary responses can still be valid when Nominatim omitted the
        # granular address key but retained the named district in the display
        # name.  Do not accept a plain city/country parent as a district.
        return result_type in {
            "administrative",
            "boundary",
        } and self._contains_location_text(candidate_text, target)

    # -------------------------------------------------------------------------
    def _context_value(
        self, signals: Sequence[LocationSignal], signal_types: set[str]
    ) -> str | None:
        values = self._context_values(signals, signal_types)
        return values[0] if values else None

    # -------------------------------------------------------------------------
    def _context_values(
        self, signals: Sequence[LocationSignal], signal_types: set[str]
    ) -> list[str]:
        values: list[str] = []
        for signal in signals:
            if signal.signal_type not in signal_types:
                continue
            value = (signal.normalized_value or signal.raw_value).strip()
            if value and self._normalize_text(value) not in {
                self._normalize_text(item) for item in values
            }:
                values.append(value)
        return values

    # -------------------------------------------------------------------------
    def _address_component(self, candidate: dict[str, Any], *keys: str) -> str | None:
        address = json_object(candidate.get("address"))
        for key in keys:
            value = address.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    # -------------------------------------------------------------------------
    def _normalize_text(self, value: str) -> str:
        normalizer = getattr(self.nominatim_service, "normalize_component", None)
        if callable(normalizer):
            # Keep the geocoder's configured normalizer when available, but
            # fall back to the same shared canonical identity used by request
            # compilation so lookup keys cannot diverge between services.
            normalized = str(normalizer(value))
        else:
            normalized = normalize_target_key(value)
        # Local-language ordinals (signage "7e Arrondissement", "1er", "3º")
        # must match the geocoder's English display ("7th Arrondissement").
        return _ORDINAL_SUFFIX.sub(r"\1", normalized)

    # -------------------------------------------------------------------------
    def _canonical_context_value(self, signal_type: str, value: str) -> str:
        normalized = self._normalize_text(value)
        if signal_type != "country":
            return normalized
        aliases = self._country_aliases(normalized)
        return sorted(aliases)[0] if aliases else normalized

    # -------------------------------------------------------------------------
    def _strip_country_suffix(self, value: str) -> str:
        normalized = self._normalize_text(value)
        if not normalized:
            return ""
        aliases = {
            self._normalize_text(alias)
            for canonical, values in self.COUNTRY_ALIASES.items()
            for alias in (canonical, *values)
        }
        for alias in sorted(aliases, key=len, reverse=True):
            if normalized == alias:
                return ""
            suffix = f" {alias}"
            if normalized.endswith(suffix):
                return normalized[: -len(suffix)].strip()
        return normalized

    # -------------------------------------------------------------------------
    def _country_aliases(self, value: str) -> set[str]:
        normalized = self._normalize_text(value)
        for canonical, aliases in self.COUNTRY_ALIASES.items():
            normalized_aliases = {
                self._normalize_text(canonical),
                *(self._normalize_text(alias) for alias in aliases),
            }
            if normalized in normalized_aliases:
                return normalized_aliases
        return {normalized} if normalized else set()

    # -------------------------------------------------------------------------
    def _known_country_aliases(self, value: str) -> set[str]:
        normalized = self._normalize_text(value)
        for canonical, aliases in self.COUNTRY_ALIASES.items():
            normalized_aliases = {
                self._normalize_text(canonical),
                *(self._normalize_text(alias) for alias in aliases),
            }
            if normalized in normalized_aliases:
                return normalized_aliases
        return set()

    # -------------------------------------------------------------------------
    def _country_codes(self, value: str) -> set[str]:
        normalized = self._normalize_text(value)
        codes = {
            "united kingdom": "gb",
            "uk": "gb",
            "great britain": "gb",
            "united states": "us",
            "usa": "us",
            "italy": "it",
            "italia": "it",
            "germany": "de",
            "deutschland": "de",
            "france": "fr",
            "spain": "es",
            "espana": "es",
            "españa": "es",
            "netherlands": "nl",
            "holland": "nl",
            "australia": "au",
            "canada": "ca",
            "iceland": "is",
            "island": "is",
            "japan": "jp",
            "nihon": "jp",
            "nippon": "jp",
            "switzerland": "ch",
            "schweiz": "ch",
            "suisse": "ch",
            "svizzera": "ch",
            "georgia": "ge",
        }
        values = self._country_aliases(normalized) or {normalized}
        catalog = self._catalog_country_codes()
        return {codes.get(item) or catalog.get(item, item) for item in values if item}

    # -------------------------------------------------------------------------
    def _catalog_country_codes(self) -> dict[str, str]:
        """Normalized country name/alias to lowercase ISO2 from the reference catalog."""

        if self._catalog_codes is None:
            reference = load_reference_catalog()
            lookup = {
                self._normalize_text(entry.name): entry.iso2.lower()
                for entry in reference.countries
            }
            lookup.update(
                {
                    self._normalize_text(entry.alias): entry.iso2.lower()
                    for entry in reference.country_aliases
                }
            )
            self._catalog_codes = lookup
        return self._catalog_codes

    # -------------------------------------------------------------------------
    def _hierarchy_entry(
        self,
        signal: LocationSignal,
        *,
        canonical_label: str | None = None,
        signal_type: str | None = None,
        source: str | None = None,
    ) -> LocationHierarchyEntry:
        return LocationHierarchyEntry(
            signal_type=signal_type or signal.signal_type,
            raw_value=signal.raw_value,
            normalized_value=signal.normalized_value or signal.raw_value,
            confidence=self._bounded_confidence(signal.confidence, 0.0),
            source=source or signal.source,
            canonical_label=canonical_label,
        )

    # -------------------------------------------------------------------------
    def _build_hierarchy(
        self,
        *,
        signal: LocationSignal,
        context_signals: Sequence[LocationSignal],
        geocoded: dict[str, Any],
        canonical_label: str,
    ) -> LocationHierarchy:
        hierarchy_signal_type = signal.signal_type
        geocoder_type = self._normalize_text(
            str(geocoded.get("selected_result_type") or "")
        )
        geocoder_address_type = self._normalize_text(
            str(geocoded.get("selected_address_type") or "")
        )
        if signal.signal_type in {"city", "municipality"} and (
            geocoder_type in self.DISTRICT_RESULT_TYPES
            or geocoder_address_type in self.DISTRICT_ADDRESS_TYPES
        ):
            hierarchy_signal_type = "district"
        target = self._hierarchy_entry(
            signal,
            canonical_label=canonical_label or None,
            # Keep the user's semantic granularity in the hierarchy even
            # when the provider uses a related result type such as ``suburb``
            # for a district/neighborhood.
            signal_type=hierarchy_signal_type,
        )
        parents: list[LocationHierarchyEntry] = []
        seen: set[tuple[str, str]] = set()
        for parent in sorted(
            (
                item
                for item in context_signals
                if item.signal_type not in self.DEICTIC_SIGNAL_TYPES
            ),
            key=lambda item: self.SPECIFICITY_BY_SIGNAL_TYPE.get(item.signal_type, 0),
            reverse=True,
        ):
            value = parent.normalized_value or parent.raw_value
            key = (
                parent.signal_type,
                self._canonical_context_value(parent.signal_type, value),
            )
            if not key[1] or key in seen:
                continue
            seen.add(key)
            parents.append(
                self._hierarchy_entry(
                    parent,
                    canonical_label=self._geocoder_parent_label(
                        geocoded, parent.signal_type
                    )
                    or value,
                )
            )

        inferred = (
            (
                "city",
                self._address_component(
                    geocoded, "city", "town", "village", "municipality"
                ),
            ),
            (
                "region",
                self._address_component(
                    geocoded, "state", "region", "province", "county"
                ),
            ),
            ("country", self._address_component(geocoded, "country")),
        )
        for parent_type, label in inferred:
            if not label or parent_type == target.signal_type:
                continue
            key = (parent_type, self._canonical_context_value(parent_type, label))
            if not key[1] or key in seen:
                continue
            seen.add(key)
            parents.append(
                LocationHierarchyEntry(
                    signal_type=parent_type,
                    raw_value=label,
                    normalized_value=label,
                    confidence=target.confidence,
                    source="geocoder",
                    canonical_label=label,
                )
            )
        parents.sort(
            key=lambda item: self.SPECIFICITY_BY_SIGNAL_TYPE.get(item.signal_type, 0),
            reverse=True,
        )
        return LocationHierarchy(target=target, parents=parents)

    # -------------------------------------------------------------------------
    def _geocoder_parent_label(
        self, geocoded: dict[str, Any], signal_type: str
    ) -> str | None:
        if signal_type == "country":
            return self._address_component(geocoded, "country")
        if signal_type in {"city", "municipality"}:
            return self._address_component(
                geocoded, "city", "town", "village", "municipality"
            )
        if signal_type in {"neighborhood", "district"}:
            return self._address_component(
                geocoded,
                "neighbourhood",
                "neighborhood",
                "suburb",
                "quarter",
                "city_district",
                "district",
                "borough",
                "locality",
            )
        if signal_type in {"region", "state", "province", "county"}:
            return self._address_component(
                geocoded, "state", "region", "province", "county"
            )
        return None

    # -------------------------------------------------------------------------
    def _contains_location_text(self, haystack: str, needle: str) -> bool:
        def tokenize(value: str) -> list[str]:
            return re.findall(r"[a-z0-9]+", value.casefold())

        needle_tokens = tokenize(needle)
        if len(needle_tokens) > 1 and needle_tokens[0] == "the":
            # "The Louvre" is indexed as "Musée du Louvre": the article is
            # wording, not part of the name to verify.
            needle_tokens = needle_tokens[1:]
        haystack_tokens = tokenize(haystack)
        if not needle_tokens or not haystack_tokens:
            return False
        width = len(needle_tokens)
        if any(
            haystack_tokens[index : index + width] == needle_tokens
            for index in range(len(haystack_tokens) - width + 1)
        ):
            return True
        return all(token in set(haystack_tokens) for token in needle_tokens)

    # -------------------------------------------------------------------------
    def _context_matches(
        self, actual: str, expected: str, *, country: bool = False
    ) -> bool:
        """Match a geocoder component against a canonical parent signal.

        Extraction may normalize a parent signal to a hierarchical label such
        as Rome, Roma Capitale, Lazio, Italy while the geocoder returns only
        the locality component Rome. Accept either direction of token
        containment so a verified locality is not rejected merely because the
        two systems use different label granularity. Unrelated compounds
        still fail because neither complete token set contains the other.
        """

        if country and self._country_aliases(actual).intersection(
            self._country_aliases(expected)
        ):
            return True
        return self._contains_location_text(
            actual, expected
        ) or self._contains_location_text(expected, actual)

    # -------------------------------------------------------------------------
    @classmethod
    def _location_from_memory(cls, active: dict[str, Any]) -> ResolvedLocation | None:
        if not active:
            return None
        latitude = cls._number(active.get("latitude"))
        longitude = cls._number(active.get("longitude"))
        label = str(active.get("label") or "").strip()
        if not label or not cls._valid_coordinates(latitude, longitude):
            return None
        assert latitude is not None and longitude is not None
        try:
            return ResolvedLocation(
                label=label,
                latitude=latitude,
                longitude=longitude,
                country=active.get("country")
                if isinstance(active.get("country"), str)
                else None,
                city=active.get("city")
                if isinstance(active.get("city"), str)
                else None,
                address=active.get("address")
                if isinstance(active.get("address"), str)
                else None,
                source=str(active.get("source") or "memory"),
                confidence=cls._bounded_confidence(active.get("confidence"), 0.85),
                location_type=active.get("location_type")
                if isinstance(active.get("location_type"), str)
                else None,
                location_class=active.get("location_class")
                if isinstance(active.get("location_class"), str)
                else None,
                bbox=cls._valid_bbox(active.get("bbox")),
                bbox_source=active.get("bbox_source")
                if isinstance(active.get("bbox_source"), str)
                else None,
                provenance=cls._provenance_from_memory(active),
                hierarchy=(
                    LocationHierarchy.model_validate(active.get("hierarchy"))
                    if isinstance(active.get("hierarchy"), dict)
                    else None
                ),
            )
        except TypeError, ValueError:
            return None

    # -------------------------------------------------------------------------
    @staticmethod
    def _number(value: object) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            return None
        try:
            number = float(value)
        except TypeError, ValueError:
            return None
        return number if math.isfinite(number) else None

    # -------------------------------------------------------------------------
    @staticmethod
    def _valid_coordinates(latitude: float | None, longitude: float | None) -> bool:
        return (
            latitude is not None
            and longitude is not None
            and math.isfinite(latitude)
            and math.isfinite(longitude)
            and -90.0 <= latitude <= 90.0
            and -180.0 <= longitude <= 180.0
        )

    # -------------------------------------------------------------------------
    @classmethod
    def _valid_bbox(cls, value: object) -> list[float] | None:
        if not isinstance(value, (list, tuple)):
            return None
        values = cast(list[object] | tuple[object, ...], value)
        if len(values) != 4:
            return None
        numbers = [cls._number(item) for item in values]
        if any(item is None for item in numbers):
            return None
        west, south, east, north = numbers
        assert west is not None and south is not None
        assert east is not None and north is not None
        if not (-180 <= west <= 180 and -180 <= east <= 180):
            return None
        if not (-90 <= south <= 90 and -90 <= north <= 90):
            return None
        if west > east or south > north:
            return None
        return [west, south, east, north]

    # -------------------------------------------------------------------------
    @classmethod
    def _bounded_confidence(cls, value: object, fallback: float) -> float:
        number = cls._number(value)
        if number is None:
            number = fallback
        return max(0.0, min(1.0, number))

    # -------------------------------------------------------------------------
    @staticmethod
    def _provenance_from_geocoded(
        value: dict[str, Any],
    ) -> LocationResolutionProvenance | None:
        provider = str(value.get("provider") or "").strip()
        fetched_at = value.get("fetched_at")
        if not provider or fetched_at is None:
            return None
        try:
            return LocationResolutionProvenance.model_validate(
                {
                    "provider": provider,
                    "source_url": value.get("source_url"),
                    "fetched_at": fetched_at,
                    "result_status": value.get("result_status") or "ok",
                    "result_type": value.get("result_type") or "location",
                }
            )
        except TypeError, ValueError:
            return None

    # -------------------------------------------------------------------------
    @staticmethod
    def _provenance_from_memory(
        value: dict[str, Any],
    ) -> LocationResolutionProvenance | None:
        raw = value.get("provenance")
        if not isinstance(raw, dict):
            return None
        try:
            return LocationResolutionProvenance.model_validate(raw)
        except TypeError, ValueError:
            return None

    # -------------------------------------------------------------------------
    def build_ambiguity_question(
        self,
        candidates: Sequence[LocationSignal],
        *,
        reason: str = "Multiple location signals have similar confidence.",
    ) -> ClarificationRequest:
        options: list[str] = []
        for candidate in candidates:
            label = str(candidate.normalized_value or candidate.raw_value or "").strip()
            if label and label not in options:
                options.append(label)
        return ClarificationRequest(
            question=f"Which location do you mean: {', '.join(options)}?",
            reason=reason,
            missing_fields=["location"],
            # A partial candidate list would hide valid answers; offer the
            # choices only when every one of them fits the widget.
            options=options if len(options) <= CLARIFICATION_MAX_OPTIONS else [],
        )

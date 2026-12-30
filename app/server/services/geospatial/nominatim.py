from __future__ import annotations

from server.common.typing import is_json_array, is_json_object, json_object

import asyncio
import json
import math
import re
import socket
import threading
import time
import unicodedata
from collections import OrderedDict
from datetime import UTC, datetime
from difflib import SequenceMatcher
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from server.common.constants import (
    NOMINATIM_REVERSE_PATH,
    NOMINATIM_SEARCH_PATH,
)
from server.common.logger import logger
from server.configurations.settings import NominatimSettings
from server.services.geospatial.place_titles import PlaceTitleLookup


_CITY_RESULT_TYPES = {"city", "town", "village", "municipality", "hamlet"}
_LOCALITY_KEYS = ("city", "town", "village", "municipality")
_PARENT_KEYS = ("county", "state_district", "state", "region", "province")
_ADMINISTRATIVE_CLASSES = {"administrative", "boundary"}
# Kinds of object a request names outright: when the geocoder has none for the
# full phrase, a shorter form of the name is worth trying.
_DISTINCT_OBJECT_KINDS = {"airport", "river", "station"}
# Stops and entrances are named after the place they serve.
_NAMED_AFTER_TYPES = {
    "bus_stop",
    "platform",
    "stop",
    "subway_entrance",
    "train_station_entrance",
    "tram_stop",
}
# Kinds whose common name may differ from the name the geocoder indexes.
_TITLE_LOOKUP_KINDS = _DISTINCT_OBJECT_KINDS | {"feature", "landmark", "region"}
# A result this obscure and without a Wikidata entity is probably a namesake.
_OBSCURE_IMPORTANCE = 0.2
_TITLE_SEARCH_DEGREES = 2.5
# Alternate-name key under which a verified wording of the request is kept.
REQUESTED_NAME_KEY = "alt_name:requested"
# The kind of place written in the language of the country it is in.
_LOCAL_KIND_RE = {
    "station": re.compile(
        r"^(?:stazione|gare|bahnhof|estaci[oó]n|esta[cç][aã]o)\s+"
        r"(?:(?:di|de|del|della|da|do|du)\s+|d')?(?P<name>\S.*)$",
        re.IGNORECASE,
    ),
    "airport": re.compile(
        r"^(?:aeroporto|a[eé]roport|aeropuerto|flughafen)\s+"
        r"(?:(?:di|de|del|della|da|do|du)\s+|d')?(?P<name>\S.*)$",
        re.IGNORECASE,
    ),
}
_ROAD_DESCRIPTORS = frozenset(
    {
        "autobahn",
        "autopista",
        "autoroute",
        "autostrada",
        "freeway",
        "highway",
        "motorway",
    }
)
_NON_ROAD_CLASSES = {"aeroway", "amenity", "railway", "shop", "tourism", "waterway"}
# Objects along a road that carry its number but are not the road.
_ROADSIDE_TYPES = {
    "bus_stop",
    "motorway_junction",
    "platform",
    "rest_area",
    "services",
    "traffic_signals",
}
_PHYSICAL_AREA_TYPES = {
    "archipelago",
    "bay",
    "desert",
    "lagoon",
    "mountain_range",
    "peninsula",
    "plateau",
    "sea",
    "valley",
}
_STATE_LEVEL_EXPECTATIONS = {"administrative_geometry", "region", "state", "province"}


###############################################################################
def _is_administrative_area(class_name: str, type_name: str) -> bool:
    """Whether a result is an administrative area.

    A protected area such as a national park is also mapped as a boundary, but
    it is a place in its own right.
    """

    return class_name in _ADMINISTRATIVE_CLASSES and type_name not in {
        "national_park",
        "protected_area",
    }


###############################################################################
def _normalize_provider_item(item: dict[str, Any]) -> dict[str, Any]:
    """Name the feature class ``class``: the ``jsonv2`` format says ``category``."""

    return {**item, "class": item.get("class") or item.get("category") or ""}


###############################################################################
def _leading_importance(items: list[dict[str, Any]]) -> float:
    return float(items[0].get("geocoder_importance") or 0.0) if items else 0.0


###############################################################################
def _name_after_local_kind(address: str | None, expected: str | None) -> str:
    pattern = _LOCAL_KIND_RE.get(str(expected or ""))
    match = pattern.match(str(address or "").strip()) if pattern else None
    return match.group("name").strip() if match else ""


###############################################################################
def _with_requested_name(candidate: dict[str, Any], name: str | None) -> dict[str, Any]:
    """Keep the requested wording as an alternate name of a verified result."""

    return {
        **candidate,
        "namedetails": {
            **json_object(candidate.get("namedetails")),
            REQUESTED_NAME_KEY: str(name or "").strip(),
        },
    }


###############################################################################
class GeocoderUnavailableError(RuntimeError):
    """The geocoder did not answer, which says nothing about the place."""


###############################################################################
class NominatimService:
    GENERIC_QUERY_FILLERS = frozenset({"the", "central", "main", "centre", "center"})
    LEADING_ARTICLE_RE = re.compile(r"^the\s+(?P<name>\S.*)$", re.IGNORECASE)
    # Provider importance gap that justifies dropping a leading article.
    ARTICLE_PROMINENCE_MARGIN = 0.2
    # "central Padua" asks for Padua: the qualifier is not part of the name.
    CENTRE_QUALIFIER_RE = re.compile(
        r"^(?:central|downtown)\s+(?P<name>\S.*)$", re.IGNORECASE
    )
    # Share of the leading importance that makes an exactly named rival comparable.
    COMPARABLE_IMPORTANCE = 0.9
    GENERIC_QUERY_DESCRIPTORS = frozenset(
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
            "neighborhood",
            "neighbourhood",
            "quarter",
            "borough",
            "airport",
            "landmark",
            "mount",
            "river",
            "road",
            "station",
            "railway",
            "rail",
            "train",
            "bus",
            "metro",
            "subway",
            "tram",
            "area",
            "zona",
            "quartiere",
        }
    )
    TRANSIENT_ATTEMPTS = 3
    TRANSIENT_BACKOFF_S = 1.0
    ACRONYM_STOP_WORDS = frozenset(
        {"a", "an", "and", "at", "de", "del", "di", "la", "of", "the"}
    )

    # -------------------------------------------------------------------------
    def __init__(
        self,
        user_agent: str | None = None,
        timeout: float | None = None,
        *,
        settings: NominatimSettings | None = None,
        place_titles: PlaceTitleLookup | None = None,
    ) -> None:
        self.place_titles = place_titles
        configured = settings or NominatimSettings()
        self.base_url = configured.base_url
        self.user_agent = user_agent or configured.user_agent
        default_timeout = configured.timeout
        self.timeout = timeout if timeout is not None else default_timeout
        self._request_lock = threading.Lock()
        self._last_request_started_at = 0.0
        self._min_request_interval_s = 1.0
        self._search_cache: OrderedDict[str, list[dict[str, Any]]] = OrderedDict()
        self._reverse_cache: OrderedDict[str, dict[str, Any] | None] = OrderedDict()
        self._max_cache_entries = 128

    # -------------------------------------------------------------------------
    async def extract_coordinates(
        self,
        address: str | None,
        city: str | None,
        country_name: str | None,
        country_code: str | None,
        limit: int = 5,
        expected_location_type: str | None = None,
    ) -> dict[str, Any] | None:
        queries = self.compose_query_variants(address, city, country_name)
        if not queries:
            return None
        local_name = _name_after_local_kind(address, expected_location_type)
        local_query = ""
        if local_name:
            # "stazione di Bari" is indexed as "Bari Centrale".
            local_query = self.compose_query(
                f"{local_name} {expected_location_type}", city, country_name
            )
            queries.insert(1, local_query)
        elif expected_location_type in {"airport", "station"} and (
            expected_location_type not in self.tokenize(address)
        ):
            # "Schiphol" alone finds only the hamlet the airport is named after.
            queries.insert(
                1,
                self.compose_query(
                    f"{address} {expected_location_type}", city, country_name
                ),
            )
        effective_limit = max(1, min(10, int(limit or 1)))
        ranked: list[dict[str, Any]] = []
        fallback_ranked: list[dict[str, Any]] = []
        selected_query = queries[0]
        fallback_query = queries[0]
        fetched_at = datetime.now(UTC)
        for query_index, candidate_query in enumerate(queries):
            params: dict[str, str] = {
                "q": candidate_query,
                "format": "jsonv2",
                "addressdetails": "1",
                "namedetails": "1",
                # Carries the place's Wikidata identifier for fact lookups.
                "extratags": "1",
                # Prefer a stable validation language while retaining the
                # provider's alternate names in ``namedetails``.  This lets
                # the resolver accept user-language names without depending
                # on the server's locale or on one display-name spelling.
                "accept-language": "en",
                "limit": str(effective_limit),
            }
            if country_code:
                params["countrycodes"] = country_code.lower()
            response = await asyncio.to_thread(self.perform_request, params)
            if expected_location_type in _STATE_LEVEL_EXPECTATIONS and not any(
                item.get("type") == "administrative"
                or item.get("addresstype") in _STATE_LEVEL_EXPECTATIONS
                for item in response
            ):
                # The many river segments called "Amazonas" crowd out the state.
                response = (
                    await asyncio.to_thread(
                        self.perform_request, {**params, "featureType": "state"}
                    )
                    or response
                )
            if not response:
                continue
            candidate_address = (
                candidate_query
                if query_index > 0
                and self._is_mount_name_variant(address, candidate_query)
                else address
            )
            if local_query and candidate_query == local_query:
                candidate_address = local_name
            candidate_ranked = self.rank_candidates(
                response,
                address=candidate_address or "",
                city=city,
                country_name=country_name,
                country_code=country_code,
                query=candidate_query,
                expected_location_type=expected_location_type,
                fetched_at=fetched_at,
            )
            if not candidate_ranked:
                continue
            if str(expected_location_type or "").strip().lower() in {
                "city",
                "municipality",
            }:
                qualified_candidates = [
                    candidate
                    for candidate in candidate_ranked
                    if self._city_candidate_matches_query(candidate, candidate_query)
                ]
                if qualified_candidates:
                    qualified_ids = {
                        id(candidate) for candidate in qualified_candidates
                    }
                    candidate_ranked = qualified_candidates + [
                        candidate
                        for candidate in candidate_ranked
                        if id(candidate) not in qualified_ids
                    ]
            if (
                query_index == 0
                and len(queries) > 1
                and self._should_try_mount_name_variant(
                    address,
                    expected_location_type,
                    queries[1],
                    candidate_ranked,
                )
            ):
                fallback_ranked = candidate_ranked
                fallback_query = candidate_query
                continue
            if expected_location_type in _DISTINCT_OBJECT_KINDS | {"road"} and not (
                self._is_requested_kind(
                    candidate_ranked[0], str(expected_location_type)
                )
                and (
                    # A disused military field also reads "aeroporto di Bari".
                    not local_query
                    or candidate_query == local_query
                    or candidate_ranked[0].get("wikidata_id")
                )
            ):
                if not fallback_ranked:
                    fallback_ranked = candidate_ranked
                    fallback_query = candidate_query
                continue
            ranked = candidate_ranked
            selected_query = candidate_query
            if local_query and candidate_query == local_query:
                ranked = [
                    _with_requested_name(candidate, address) for candidate in ranked
                ]
            break
        if not ranked and fallback_ranked:
            ranked = fallback_ranked
            selected_query = fallback_query
        article_free = await self._article_free_ranking(
            address,
            city,
            country_name,
            country_code,
            effective_limit,
            expected_location_type,
            fetched_at,
            ranked,
        )
        if article_free is not None:
            ranked, selected_query = article_free
        if not city and self._may_be_indexed_differently(
            ranked, expected_location_type
        ):
            titled = await self._titled_candidate(
                address,
                country_name,
                country_code,
                expected_location_type,
                fetched_at,
            )
            if titled is not None:
                return titled
        if not ranked:
            return None
        selected = dict(ranked[0])
        ambiguous_candidates = self._find_ambiguous_candidates(
            ranked,
            expected_location_type=expected_location_type,
            query=selected_query,
            has_parent_context=bool(
                city
                or country_name
                or country_code
                or any("," in item for item in queries)
            ),
        )
        if ambiguous_candidates:
            selected["ambiguous_candidates"] = ambiguous_candidates
        return selected

    # -------------------------------------------------------------------------
    def _may_be_indexed_differently(
        self, ranked: list[dict[str, Any]], expected_location_type: str | None
    ) -> bool:
        if self.place_titles is None or (
            expected_location_type not in _TITLE_LOOKUP_KINDS
        ):
            return False
        if not ranked:
            return True
        if expected_location_type in _DISTINCT_OBJECT_KINDS and not (
            self._is_requested_kind(ranked[0], expected_location_type)
        ):
            return True
        if expected_location_type == "region" and (
            ranked[0].get("selected_address_type") in _CITY_RESULT_TYPES
        ):
            # "Patagonia" is also a town in Arizona.
            return True
        return (
            not ranked[0].get("wikidata_id")
            and _leading_importance(ranked) < _OBSCURE_IMPORTANCE
        )

    # -------------------------------------------------------------------------
    async def _titled_candidate(
        self,
        address: str | None,
        country_name: str | None,
        country_code: str | None,
        expected_location_type: str | None,
        fetched_at: datetime,
    ) -> dict[str, Any] | None:
        """Find a place by its encyclopedia title and verify it by identifier.

        The geocoder's result must carry the same Wikidata entity as the title,
        so another place of a similar name is never accepted.
        """

        name = str(address or "").strip()
        if self.place_titles is None or not name or "," in name:
            return None
        names = [name]
        if expected_location_type in _DISTINCT_OBJECT_KINDS and (
            expected_location_type not in self.tokenize(name)
        ):
            # "Po" alone is ambiguous where "Po river" is not.
            names.insert(0, f"{name} {expected_location_type}")
        for candidate_name in names:
            title = await self.place_titles.find(candidate_name)
            if title is None:
                continue
            for query in dict.fromkeys((title.title, candidate_name)):
                params = {
                    "q": self.compose_query(query, None, country_name),
                    "format": "jsonv2",
                    "addressdetails": "1",
                    "namedetails": "1",
                    "extratags": "1",
                    "accept-language": "en",
                    "limit": "10",
                }
                if code := country_code or title.country_code:
                    params["countrycodes"] = code.lower()
                if title.latitude is not None and title.longitude is not None:
                    # Many small streams are called "Po"; look near the right one.
                    params["viewbox"] = ",".join(
                        f"{value:g}"
                        for value in (
                            max(-180.0, title.longitude - _TITLE_SEARCH_DEGREES),
                            min(90.0, title.latitude + _TITLE_SEARCH_DEGREES),
                            min(180.0, title.longitude + _TITLE_SEARCH_DEGREES),
                            max(-90.0, title.latitude - _TITLE_SEARCH_DEGREES),
                        )
                    )
                for item in await asyncio.to_thread(self.perform_request, params):
                    formatted = self.format_result(
                        item,
                        address=title.title,
                        city=None,
                        country_name=country_name,
                        country_code=country_code,
                        query=query,
                        fetched_at=fetched_at,
                    )
                    if (
                        formatted is not None
                        and formatted.get("wikidata_id") == title.wikidata_id
                        and (
                            expected_location_type not in _DISTINCT_OBJECT_KINDS
                            or self._is_requested_kind(
                                formatted, str(expected_location_type)
                            )
                        )
                    ):
                        return _with_requested_name(formatted, name)
        return None

    # -------------------------------------------------------------------------
    async def _article_free_ranking(
        self,
        address: str | None,
        city: str | None,
        country_name: str | None,
        country_code: str | None,
        limit: int,
        expected_location_type: str | None,
        fetched_at: datetime,
        ranked: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], str] | None:
        """Retry "The Louvre" as "Louvre" when the article hides the famous place.

        The geocoder indexes landmarks without the English article, so "The
        Louvre" matches only an obscure peak that carries the article in its
        name. The article-free result replaces it only when it is clearly more
        prominent, which keeps names such as "The Hague" intact. "Central
        Padua" is retried as the city "Padua" unless a place has that very name.
        """

        text = str(address or "").strip()
        match = self.LEADING_ARTICLE_RE.match(text)
        if match is None:
            match = self.CENTRE_QUALIFIER_RE.match(text)
            if match is None or (ranked and self._names_query(ranked[0], text)):
                return None
            expected_location_type = "city"
        reduced = match.group("name").strip()
        query = self.compose_query(reduced, city, country_name)
        if not reduced or not query:
            return None
        params: dict[str, str] = {
            "q": query,
            "format": "jsonv2",
            "addressdetails": "1",
            "namedetails": "1",
            "extratags": "1",
            "accept-language": "en",
            "limit": str(limit),
        }
        if country_code:
            params["countrycodes"] = country_code.lower()
        response = await asyncio.to_thread(self.perform_request, params)
        if not response:
            return None
        candidates = self.rank_candidates(
            response,
            address=reduced,
            city=city,
            country_name=country_name,
            country_code=country_code,
            query=query,
            expected_location_type=expected_location_type,
            fetched_at=fetched_at,
        )
        if not candidates:
            return None
        if expected_location_type == "city" and not _CITY_RESULT_TYPES.intersection(
            {
                candidates[0]["selected_result_type"],
                candidates[0]["selected_address_type"],
            }
        ):
            return None

        if (
            _leading_importance(candidates)
            < _leading_importance(ranked) + self.ARTICLE_PROMINENCE_MARGIN
        ):
            return None
        return candidates, query

    # -------------------------------------------------------------------------
    def _is_mount_name_variant(self, address: str | None, candidate_query: str) -> bool:
        normalized_address = self.normalize_component(address or "")
        normalized_query = self.normalize_component(candidate_query)
        for prefix in ("mount ", "mt "):
            if not normalized_address.startswith(prefix):
                continue
            reduced_name = normalized_address[len(prefix) :].strip()
            reduced_tokens = reduced_name.split()
            query_tokens = normalized_query.split()
            return bool(
                reduced_tokens and query_tokens[: len(reduced_tokens)] == reduced_tokens
            )
        return False

    # -------------------------------------------------------------------------
    def _should_try_mount_name_variant(
        self,
        address: str | None,
        expected_location_type: str | None,
        candidate_query: str,
        ranked: list[dict[str, Any]],
    ) -> bool:
        expected = str(expected_location_type or "").strip().lower()
        if expected not in {"feature", "landmark"}:
            return False
        if not self._is_mount_name_variant(address, candidate_query):
            return False
        natural_types = {
            "cliff",
            "island",
            "lake",
            "massif",
            "mountain",
            "peak",
            "ridge",
            "valley",
            "volcano",
        }
        return not any(
            str(candidate.get("selected_result_class") or "").lower()
            in {"natural", "waterway"}
            or str(candidate.get("selected_result_type") or "").lower() in natural_types
            for candidate in ranked
        )

    # -------------------------------------------------------------------------
    def compose_query_variants(
        self,
        address: str | None,
        city: str | None,
        country_name: str | None,
    ) -> list[str]:
        """Build bounded provider queries for names and common descriptions.

        Facility descriptions and acronyms are often indexed differently from
        the phrase emitted by an extraction model.  The original complete
        query always runs first; reduced and acronym forms are only attempted
        when that query returns no usable candidates.
        """

        primary = self.compose_query(address, city, country_name)
        if not primary:
            return []
        variants = [primary]
        address_tokens = self.tokenize(address)
        descriptors = self.GENERIC_QUERY_DESCRIPTORS
        if city or country_name or "," in str(address or ""):
            # "A4 motorway, Italy" is indexed as "A4"; without a country the
            # bare number would match a road anywhere.
            descriptors = descriptors | _ROAD_DESCRIPTORS
        core_tokens = [token for token in address_tokens if token not in descriptors]
        core_address = " ".join(core_tokens)
        if core_address and self.normalize_component(
            core_address
        ) != self.normalize_component(address or ""):
            reduced = self.compose_query(core_address, city, country_name)
            if reduced and self.normalize_component(reduced) not in {
                self.normalize_component(item) for item in variants
            }:
                variants.append(reduced)
        acronym_tokens = [
            token for token in core_tokens if token not in self.ACRONYM_STOP_WORDS
        ]
        acronym = "".join(token[0] for token in acronym_tokens if token)
        if len(acronym) >= 3:
            acronym_query = self.compose_query(acronym, city, country_name)
            if acronym_query and self.normalize_component(acronym_query) not in {
                self.normalize_component(item) for item in variants
            }:
                variants.append(acronym_query)
        return variants

    # -------------------------------------------------------------------------
    def _is_city_level(self, candidate: dict[str, Any], query: str) -> bool:
        candidate_type = str(candidate.get("selected_result_type") or "").lower()
        if candidate_type in _CITY_RESULT_TYPES:
            candidate_text = self._candidate_text(candidate)
            return (
                self.compute_token_overlap(
                    self.tokenize(query), self.tokenize(candidate_text)
                )
                >= 0.6
            )
        if candidate_type not in {"administrative", "boundary"}:
            return False
        address_type = str(candidate.get("selected_address_type") or "").lower()
        if address_type and address_type not in _CITY_RESULT_TYPES:
            return False
        address: dict[str, Any] = json_object(candidate.get("address"))
        locality = next(
            (str(address.get(key) or "") for key in _LOCALITY_KEYS if address.get(key)),
            "",
        )
        return (
            bool(locality)
            and self.compute_token_overlap(
                self.tokenize(locality), self.tokenize(query)
            )
            >= 0.8
        )

    # -------------------------------------------------------------------------
    def _find_ambiguous_candidates(
        self,
        ranked: list[dict[str, Any]],
        *,
        expected_location_type: str | None,
        query: str,
        has_parent_context: bool,
    ) -> list[dict[str, Any]]:
        """Return close, distinct candidates at the requested granularity."""

        if len(ranked) < 2:
            return []
        expected = str(expected_location_type or "").strip().lower()
        query_tokens = self.tokenize(query)
        generic_only_query = (
            not has_parent_context
            and any(token in self.GENERIC_QUERY_DESCRIPTORS for token in query_tokens)
            and all(
                token in self.GENERIC_QUERY_DESCRIPTORS
                or token in self.GENERIC_QUERY_FILLERS
                for token in query_tokens
            )
        )
        administrative_types = {
            "country",
            "state",
            "region",
            "county",
            "province",
            "administrative",
        }

        if expected in {"city", "municipality"}:
            same_level_candidates = [
                candidate
                for candidate in ranked
                if self._is_city_level(candidate, query)
            ]
            qualified_candidates = [
                candidate
                for candidate in same_level_candidates
                if self._city_candidate_matches_query(candidate, query)
            ]
            if qualified_candidates:
                same_level_candidates = qualified_candidates
        elif generic_only_query:
            # "the central station" names no place: every station worldwide
            # fits, whatever result type the geocoder happens to return.
            same_level_candidates = list(ranked)
        elif expected in {
            "region",
            "state",
            "province",
            "county",
            "administrative_geometry",
        }:
            same_level_candidates = [
                candidate
                for candidate in ranked
                if str(candidate.get("selected_result_type") or "").lower()
                in administrative_types
                and str(candidate.get("selected_result_type") or "").lower()
                != "country"
            ]
        elif expected in {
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
            # A named object is not a rival to a road of the same name: only
            # a street, road or address request is about roads.
            about_roads = expected in {"address", "road", "street"}
            same_level_candidates: list[dict[str, Any]] = []
            for candidate in ranked:
                class_name = str(candidate.get("selected_result_class") or "").lower()
                type_name = str(candidate.get("selected_result_type") or "").lower()
                if _is_administrative_area(class_name, type_name) or (
                    class_name == "highway" and not about_roads
                ):
                    continue
                same_level_candidates.append(candidate)
            if expected in _DISTINCT_OBJECT_KINDS:
                same_level_candidates = [
                    candidate
                    for candidate in same_level_candidates
                    if self._is_requested_kind(candidate, expected)
                ] or same_level_candidates
        elif expected in {"neighborhood", "neighbourhood", "district"}:
            same_level_candidates = [
                candidate for candidate in ranked if self._district_candidate(candidate)
            ]
        elif expected == "country":
            same_level_candidates = [
                candidate
                for candidate in ranked
                if str(candidate.get("selected_result_type") or "").lower() == "country"
            ]
        else:
            first_type = str(ranked[0].get("selected_result_type") or "").lower()
            same_level_candidates = [
                candidate
                for candidate in ranked
                if first_type
                and str(candidate.get("selected_result_type") or "").lower()
                == first_type
            ]
        same_level_candidates = self._deduplicate_named_entities(same_level_candidates)
        if len(same_level_candidates) < 2:
            return []

        first = same_level_candidates[0]
        rivals = [
            candidate
            for candidate in same_level_candidates[1:]
            if not self._same_point(first, candidate)
        ]
        if expected in {"city", "municipality"} and self._names_query(first, query):
            # A rival that is not named as asked is not a reading of the request.
            rivals = [item for item in rivals if self._names_query(item, query)]
        if not rivals:
            return []
        # The most prominent rival decides, wherever its text match ranks it.
        second = max(
            rivals, key=lambda item: float(item.get("geocoder_importance") or 0.0)
        )
        first_confidence = float(first.get("confidence") or 0.0)
        second_confidence = float(second.get("confidence") or 0.0)
        confidence_gap = abs(first_confidence - second_confidence)
        first_importance = float(first.get("geocoder_importance") or 0.0)
        second_importance = float(second.get("geocoder_importance") or 0.0)
        provider_importance_gap = first_importance - second_importance
        # A name is ambiguous when same-level candidates
        # remain comparably supported.  A large provider-importance gap plus
        # a strong top confidence is deterministic evidence for a dominant
        # candidate; this avoids stopping on well-ranked global places while
        # preserving clarification for close candidates such as Cambridge.
        if not generic_only_query and (
            (first_confidence >= 0.8 and provider_importance_gap >= 0.25)
            or (
                first_confidence >= 0.7
                and provider_importance_gap >= 0.15
                and second_importance <= 0.8 * first_importance
            )
        ):
            return []
        if not has_parent_context:
            confidence_gap = 0.0
        if has_parent_context and confidence_gap >= 0.08:
            return []
        first_label = self._ambiguity_candidate_label(first, expected)
        second_label = self._ambiguity_candidate_label(second, expected)
        if not first_label or not second_label or first_label == second_label:
            return []
        return [
            {
                "display_name": first_label,
                "lat": first.get("lat"),
                "lon": first.get("lon"),
            },
            {
                "display_name": second_label,
                "lat": second.get("lat"),
                "lon": second.get("lon"),
            },
        ]

    # -------------------------------------------------------------------------
    def _ambiguity_candidate_label(
        self, candidate: dict[str, Any], expected_location_type: str
    ) -> str:
        display_name = str(candidate.get("display_name") or "").strip()
        if expected_location_type not in {"city", "municipality"}:
            return display_name

        address = json_object(candidate.get("address"))
        locality = next(
            (
                str(address.get(key) or "").strip()
                for key in _LOCALITY_KEYS
                if address.get(key)
            ),
            "",
        )
        country = str(address.get("country") or "").strip()
        if not locality or not country:
            return display_name

        region = next(
            (
                str(address.get(key) or "").strip()
                for key in ("state", "region", "province", "county")
                if address.get(key)
            ),
            "",
        )
        components: list[str] = []
        seen: set[str] = set()
        for component in (locality, region, country):
            key = self.normalize_component(component)
            if component and key not in seen:
                components.append(component)
                seen.add(key)
        return ", ".join(components) if len(components) > 1 else display_name

    # -------------------------------------------------------------------------
    @staticmethod
    def _candidate_text(candidate: dict[str, Any]) -> str:
        parts = [str(candidate.get("display_name") or "")]
        for field in ("address", "namedetails"):
            values = candidate.get(field)
            if is_json_object(values):
                parts.extend(str(value) for value in values.values())
        return " ".join(part for part in parts if part).strip()

    # -------------------------------------------------------------------------
    def _names_query(self, candidate: dict[str, Any], query: str) -> bool:
        """Whether the candidate's own name is the requested place name."""

        head = self.normalize_component(query.split(",")[0])
        name = candidate.get("name")
        if not isinstance(name, str):
            # Formatted results carry the name as the display name's head.
            name = str(candidate.get("display_name") or "").split(",")[0]
        # Language variants of the name count ("Milano"); alternate names do not.
        names = [name] + [
            value
            for key, value in json_object(candidate.get("namedetails")).items()
            if key == "name" or str(key).startswith("name:")
        ]
        return bool(head) and any(
            self.normalize_component(str(value)) == head for value in names
        )

    # -------------------------------------------------------------------------
    def _city_candidate_matches_query(
        self, candidate: dict[str, Any], query: str
    ) -> bool:
        """Match explicit city qualifiers to candidate parent components."""

        query_components = [
            self.normalize_component(part)
            for part in query.split(",")
            if self.normalize_component(part)
        ]
        if len(query_components) < 2:
            return False
        address = json_object(candidate.get("address"))
        parent_values = {
            self.normalize_component(str(address.get(key) or ""))
            for key in ("state", "region", "province", "county", "country")
            if address.get(key)
        }
        return all(component in parent_values for component in query_components[1:])

    # -------------------------------------------------------------------------
    @staticmethod
    def _same_point(left: dict[str, Any], right: dict[str, Any]) -> bool:
        try:
            return (
                abs(float(left.get("lat") or 0.0) - float(right.get("lat") or 0.0))
                < 0.01
                and abs(float(left.get("lon") or 0.0) - float(right.get("lon") or 0.0))
                < 0.01
            )
        except TypeError, ValueError:
            return False

    # -------------------------------------------------------------------------
    def _deduplicate_named_entities(
        self, candidates: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        distinct: list[dict[str, Any]] = []
        for candidate in candidates:
            if any(
                self._same_named_entity(candidate, existing) for existing in distinct
            ):
                continue
            distinct.append(candidate)
        return distinct

    # -------------------------------------------------------------------------
    def _locality_identity(self, candidate: dict[str, Any]) -> tuple[str, str, str]:
        address = json_object(candidate.get("address"))
        locality = next(
            (str(address.get(key) or "") for key in _LOCALITY_KEYS if address.get(key)),
            "",
        )
        country = str(address.get("country") or "")
        parent = next(
            (str(address.get(key) or "") for key in _PARENT_KEYS if address.get(key)),
            "",
        )
        return (
            self.normalize_component(locality),
            self.normalize_component(country),
            self.normalize_component(parent),
        )

    # -------------------------------------------------------------------------
    def _same_named_entity(self, left: dict[str, Any], right: dict[str, Any]) -> bool:
        """Recognize alternate geocoder representations of one locality.

        A boundary result and a point result can describe the same city while
        differing by a postcode or centroid.  Treating those as competing
        places creates false clarification prompts.  Require the locality and
        country to agree, plus either a shared administrative parent or a
        typed boundary/centroid pairing when the provider omits parents.
        """

        if left.get("wikidata_id") and left.get("wikidata_id") == right.get(
            "wikidata_id"
        ):
            return True
        if (
            left.get("selected_result_type") == "river"
            and right.get("selected_result_type") == "river"
            and left.get("geocoder_importance")
            and left.get("geocoder_importance") == right.get("geocoder_importance")
        ):
            # Segments of one river share the prominence of its one article.
            return True
        left_locality, left_country, left_parent = self._locality_identity(left)
        right_locality, right_country, right_parent = self._locality_identity(right)
        if not (
            left_locality
            and left_locality == right_locality
            and left_country
            and left_country == right_country
        ):
            return False
        if left_parent and right_parent:
            return left_parent == right_parent

        # Some providers omit parent fields for a municipality boundary and
        # its city centroid. Treat that pair as one locality only when the
        # typed result itself proves the relationship; two same-named cities
        # without parent evidence must remain ambiguous.
        boundary_types = {"administrative", "boundary"}
        city_types = {"city", "town", "village", "municipality"}
        result_types = {
            self.normalize_component(str(left.get("selected_result_type") or "")),
            self.normalize_component(str(right.get("selected_result_type") or "")),
        }
        if not result_types.intersection(
            boundary_types
        ) or not result_types.intersection(city_types):
            return False
        address_types = {
            self.normalize_component(str(left.get("selected_address_type") or "")),
            self.normalize_component(str(right.get("selected_address_type") or "")),
        }
        return bool(address_types.intersection(city_types))

    # -------------------------------------------------------------------------
    async def reverse_place(self, latitude: float, longitude: float) -> str | None:
        """Nearest settlement or region name, e.g. "Seville, Spain"."""
        params = {
            "lat": f"{latitude:.5f}",
            "lon": f"{longitude:.5f}",
            "format": "jsonv2",
            "zoom": "10",
            "addressdetails": "1",
            "accept-language": "en",
        }
        response = await asyncio.to_thread(self.perform_reverse_request, params)
        address = response.get("address") if response else None
        if not is_json_object(address):
            return None
        place = next(
            (
                str(address[key])
                for key in (
                    "city",
                    "town",
                    "village",
                    "municipality",
                    "county",
                    "state",
                    "region",
                )
                if address.get(key)
            ),
            None,
        )
        country = str(address.get("country") or "") or None
        parts = [part for part in (place, country) if part]
        return ", ".join(parts) if parts else None

    # -------------------------------------------------------------------------
    def compose_query(
        self, address: str | None, city: str | None, country_name: str | None
    ) -> str:
        normalized_address = (address or "").strip()
        components: list[str] = [normalized_address] if normalized_address else []
        normalized_city = self.normalize_component(city or "")
        if normalized_city and normalized_city not in self.normalize_component(
            normalized_address
        ):
            components.append(city or "")
        if country_name:
            normalized_components = self.normalize_component(" ".join(components))
            normalized_country = self.normalize_component(country_name)
            if normalized_country and normalized_country not in normalized_components:
                components.append(country_name)
        return ", ".join(component for component in components if component)

    # -------------------------------------------------------------------------
    def perform_request(self, params: dict[str, str]) -> list[dict[str, Any]]:
        cache_key = urlencode(sorted(params.items()))
        cached = self._cache_get(self._search_cache, cache_key)
        if cached is not None:
            return [_normalize_provider_item(item) for item in cached]
        data = self._perform_json_request(
            url=f"{self.base_url}?{urlencode(params)}",
            cache_key=cache_key,
            cache=self._search_cache,
            request_kind="search",
        )
        if data is None:
            raise GeocoderUnavailableError("The place lookup service did not respond.")
        if not is_json_array(data):
            return []
        return [_normalize_provider_item(item) for item in data if is_json_object(item)]

    # -------------------------------------------------------------------------
    def perform_reverse_request(self, params: dict[str, str]) -> dict[str, Any] | None:
        reverse_url = self.resolve_reverse_url()
        cache_key = urlencode(sorted(params.items()))
        cached = self._cache_get(self._reverse_cache, cache_key)
        if cached is not None:
            return dict(cached) if is_json_object(cached) else None
        data = self._perform_json_request(
            url=f"{reverse_url}?{urlencode(params)}",
            cache_key=cache_key,
            cache=self._reverse_cache,
            request_kind="reverse",
        )
        if is_json_object(data):
            return data
        return None

    # -------------------------------------------------------------------------
    def _perform_json_request(
        self,
        *,
        url: str,
        cache_key: str,
        cache: OrderedDict[str, Any],
        request_kind: str,
    ) -> Any:
        request = Request(url, headers={"User-Agent": self.user_agent})
        payload: bytes | None = None
        for attempt in range(1, self.TRANSIENT_ATTEMPTS + 1):
            self._wait_for_rate_limit_slot()
            try:
                with urlopen(request, timeout=self.timeout) as response:
                    payload = response.read()
                break
            except OSError as exc:
                logger.warning(
                    "Nominatim %s request failed (attempt %d): %s",
                    request_kind,
                    attempt,
                    exc,
                )
                if attempt == self.TRANSIENT_ATTEMPTS or not self._is_transient_failure(
                    exc
                ):
                    return None
                time.sleep(self.TRANSIENT_BACKOFF_S * attempt)
        if payload is None:
            return None
        try:
            data = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            logger.warning(
                "Nominatim %s response parsing failed: %s", request_kind, exc
            )
            return None
        self._cache_set(cache, cache_key, data)
        return data

    # -------------------------------------------------------------------------
    @staticmethod
    def _is_transient_failure(exc: Exception) -> bool:
        """Fast-failing outages (DNS, connection reset, 429/5xx) may recover.

        Timeouts are not retried: they already consumed the request window.
        """

        if isinstance(exc, HTTPError):
            return exc.code == 429 or exc.code >= 500
        if isinstance(exc, (socket.timeout, TimeoutError)):
            return False
        if isinstance(exc, URLError):
            return not isinstance(exc.reason, (socket.timeout, TimeoutError))
        return isinstance(exc, ConnectionError)

    # -------------------------------------------------------------------------
    def _wait_for_rate_limit_slot(self) -> None:
        with self._request_lock:
            now = time.monotonic()
            remaining = self._min_request_interval_s - (
                now - self._last_request_started_at
            )
            if remaining > 0:
                time.sleep(remaining)
            self._last_request_started_at = time.monotonic()

    # -------------------------------------------------------------------------
    def _cache_get(self, cache: OrderedDict[str, Any], key: str) -> Any:
        with self._request_lock:
            if key not in cache:
                return None
            cache.move_to_end(key)
            return cache[key]

    # -------------------------------------------------------------------------
    def _cache_set(self, cache: OrderedDict[str, Any], key: str, value: Any) -> None:
        with self._request_lock:
            cache[key] = value
            cache.move_to_end(key)
            while len(cache) > self._max_cache_entries:
                cache.popitem(last=False)

    # -------------------------------------------------------------------------
    def format_result(
        self,
        data: dict[str, Any],
        *,
        address: str | None,
        city: str | None,
        country_name: str | None,
        country_code: str | None,
        query: str,
        fetched_at: datetime | None = None,
    ) -> dict[str, Any] | None:
        try:
            latitude = float(data["lat"])
            longitude = float(data["lon"])
        except KeyError, TypeError, ValueError:
            return None
        result: dict[str, Any] = {
            "lat": latitude,
            "lon": longitude,
            "source": "nominatim",
            "selected_result_type": str(data.get("type") or ""),
            "selected_result_class": str(data.get("class") or ""),
            "selected_address_type": str(data.get("addresstype") or ""),
            "display_name": data.get("display_name"),
        }
        address_data = data.get("address")
        if is_json_object(address_data):
            result["address"] = dict(address_data)
        namedetails = data.get("namedetails")
        if is_json_object(namedetails):
            result["namedetails"] = dict(namedetails)
        extratags = data.get("extratags")
        wikidata_id = extratags.get("wikidata") if is_json_object(extratags) else None
        if isinstance(wikidata_id, str) and re.fullmatch(r"Q\d+", wikidata_id):
            result["wikidata_id"] = wikidata_id
        if fetched_at is not None:
            result.update(
                {
                    "provider": "nominatim",
                    "source_url": self.base_url,
                    "fetched_at": fetched_at.isoformat(),
                }
            )
        bounding_box = data.get("boundingbox")
        if is_json_array(bounding_box) and len(bounding_box) == 4:
            try:
                south = float(bounding_box[0])
                north = float(bounding_box[1])
                west = float(bounding_box[2])
                east = float(bounding_box[3])
                result["bbox"] = [west, south, east, north]
                result["bbox_source"] = "nominatim"
            except TypeError, ValueError:
                pass
        confidence = self.compute_confidence(
            data=data,
            address=address,
            city=city,
            country_name=country_name,
            country_code=country_code,
            query=query,
        )
        if confidence is not None:
            result["confidence"] = confidence
        try:
            result["geocoder_importance"] = float(data["importance"])
        except KeyError, TypeError, ValueError:
            pass
        return result

    # -------------------------------------------------------------------------
    def _location_type_matches(
        self,
        *,
        expected_location_type: str | None,
        data: dict[str, Any],
        address: str | None,
        query: str,
    ) -> float:
        expected = str(expected_location_type or "").strip().lower()
        if not expected:
            return 1.0
        class_name = str(data.get("class") or "").lower()
        type_name = str(data.get("type") or "").lower()
        address_data = data.get("address")
        if not is_json_object(address_data):
            address_data = {}
        if expected == "coordinates":
            return 3.0
        if expected in {"neighborhood", "neighbourhood", "district"}:
            if self._district_candidate(data):
                return 3.0
            return 0.0
        address_type = str(data.get("addresstype") or "").strip().lower()
        if expected in {"city", "municipality"} and address_type in {
            "country",
            "state",
            "region",
            "county",
            "province",
        }:
            # Nominatim can return an administrative boundary whose generic
            # ``type`` is ``administrative`` even though it is a parent
            # region.  The explicit address type is the safer granularity
            # signal for rejecting that downgrade.
            return 0.0
        administrative = _is_administrative_area(class_name, type_name)
        if expected in {"poi", "address"}:
            if administrative or type_name in {"city", "state", "region", "county"}:
                return 0.0
            return 1.0 if type_name in _NAMED_AFTER_TYPES else 2.0
        feature_scores = {
            "airport": {
                ("aeroway", "aerodrome"),
                ("aeroway", "airport"),
                ("aeroway", "heliport"),
            },
            "landmark": {
                ("amenity", "*"),
                ("boundary", "*"),
                ("building", "*"),
                ("historic", "*"),
                ("leisure", "*"),
                ("man_made", "*"),
                ("natural", "*"),
                ("tourism", "*"),
            },
            "river": {
                ("waterway", "river"),
            },
            "road": {
                ("highway", "*"),
            },
            "station": {
                ("amenity", "bus_station"),
                ("public_transport", "station"),
                ("railway", "station"),
                ("railway", "halt"),
            },
        }
        if expected in feature_scores:
            if administrative:
                return 0.0
            if expected == "road" and (
                type_name in _ROADSIDE_TYPES or type_name.endswith("_link")
            ):
                return 0.5
            candidates_for_type = feature_scores[expected]
            if (class_name, type_name) in candidates_for_type or (
                class_name,
                "*",
            ) in candidates_for_type:
                return 3.0
            return 0.5
        if expected == "feature":
            return 0.0 if administrative else 1.0
        if expected == "city" and type_name in {
            "city",
            "town",
            "village",
            "municipality",
        }:
            return 3.0
        if expected in {"city", "municipality"} and type_name in {
            "administrative",
            "boundary",
        }:
            locality = next(
                (
                    str(address_data.get(key) or "")
                    for key in (
                        "city",
                        "town",
                        "village",
                        "municipality",
                    )
                    if address_data.get(key)
                ),
                "",
            )
            candidate_text = self._candidate_text(data)
            target_tokens = self.tokenize(address) or self.tokenize(query)
            if locality and (
                self.compute_token_overlap(
                    self.tokenize(locality), self.tokenize(query)
                )
                >= 0.8
                or self.compute_token_overlap(
                    target_tokens, self.tokenize(candidate_text)
                )
                >= 0.8
            ):
                # Some geocoders represent a city boundary as an administrative
                # result while still returning the city in address details. It
                # remains the specific city target and must outrank its parent.
                return 3.0
            if target_tokens and (
                self.compute_token_overlap(target_tokens, self.tokenize(candidate_text))
                >= 0.8
            ):
                # Some localized geocoder responses omit a city address field
                # but put the requested locality in the display name.
                return 3.0
            return 0.0
        if expected in {"city", "municipality"} and type_name in {
            "country",
            "state",
            "region",
            "county",
            "province",
        }:
            # A parent result must never outrank a more specific city result.
            return 0.0
        if expected == "administrative_geometry":
            if type_name in {
                "country",
                "state",
                "region",
                "county",
                "province",
                "administrative",
            } or address_type in {
                "country",
                "state",
                "region",
                "county",
                "province",
            }:
                return 3.0
            return 0.0
        if expected == "region" and type_name in {"state", "region", "county"}:
            return 3.0
        if expected in {"region", "state", "province", "county"} and type_name in {
            "administrative",
            "boundary",
        }:
            return 2.0
        return 1.0

    # -------------------------------------------------------------------------
    def _is_requested_kind(self, candidate: dict[str, Any], expected: str) -> bool:
        return (
            self._location_type_matches(
                expected_location_type=expected,
                data={
                    "class": candidate.get("selected_result_class"),
                    "type": candidate.get("selected_result_type"),
                },
                address=None,
                query="",
            )
            >= 3.0
        )

    # -------------------------------------------------------------------------
    @staticmethod
    def _district_candidate(data: dict[str, Any]) -> bool:
        district_types = {
            "neighbourhood",
            "neighborhood",
            "suburb",
            "quarter",
            "city_district",
            "district",
            "borough",
            "locality",
        }
        result_type = str(data.get("type") or "").strip().lower()
        address_type = str(data.get("addresstype") or "").strip().lower()
        return result_type in district_types or address_type in district_types

    # -------------------------------------------------------------------------
    def rank_candidates(
        self,
        candidates: list[dict[str, Any]],
        *,
        address: str | None,
        city: str | None,
        country_name: str | None,
        country_code: str | None,
        query: str,
        expected_location_type: str | None,
        fetched_at: datetime | None = None,
    ) -> list[dict[str, Any]]:
        scored: list[tuple[float, float, dict[str, Any]]] = []
        normalized_query = self.normalize_component(query)
        for candidate in candidates:
            if not self._candidate_matches_requested_target(
                candidate,
                address=address,
                expected_location_type=expected_location_type,
            ):
                # Search providers frequently return a nearby child feature
                # when a named parent facility is not indexed under the
                # complete phrase.  A partial acronym hit is not sufficient
                # evidence that the child is the requested target.
                continue
            formatted = self.format_result(
                candidate,
                address=address,
                city=city,
                country_name=country_name,
                country_code=country_code,
                query=query,
                fetched_at=fetched_at,
            )
            if not is_json_object(formatted):
                continue
            display_name = self.normalize_component(
                str(candidate.get("display_name") or "")
            )
            text_bonus = (
                0.1 if normalized_query and normalized_query in display_name else 0.0
            )
            confidence = float(formatted.get("confidence") or 0.0)
            location_type_bonus = self._location_type_matches(
                expected_location_type=expected_location_type,
                data=candidate,
                address=address,
                query=query,
            )
            if (
                expected_location_type == "region"
                and candidate.get("type") in _PHYSICAL_AREA_TYPES
                and self._names_query(candidate, query)
            ):
                # "Sahara" is a desert, not whichever city sounds like it.
                location_type_bonus = 3.0
            if (
                expected_location_type in {"city", "municipality"}
                and location_type_bonus >= 3.0
                and self._names_query(candidate, query)
            ):
                # A locality named exactly as asked outranks one that only
                # contains the name ("Saint-Etienne" vs "Saint-Etienne-la-Cigogne").
                location_type_bonus += 0.2
            # Confidence rewards tight bounding boxes, so a same-name hamlet
            # can outscore a major city; the provider's prominence breaks it.
            # For an airport, a river or a station prominence decides: "Bari
            # airport" is not San Nicolás de Bari's airfield in Cuba.
            weight = 1.0 if expected_location_type in _DISTINCT_OBJECT_KINDS else 0.3
            importance_bonus = weight * float(
                formatted.get("geocoder_importance") or 0.0
            )
            score = confidence + text_bonus + location_type_bonus + importance_bonus
            scored.append((location_type_bonus, score, formatted))
        scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
        ranked = [item[2] for item in scored]
        if expected_location_type == "city":
            self._prefer_locality_point(ranked)
        elif expected_location_type not in _DISTINCT_OBJECT_KINDS:
            self._prefer_exact_name(ranked, address or query)
        return ranked

    # -------------------------------------------------------------------------
    def _prefer_exact_name(self, ranked: list[dict[str, Any]], name: str) -> None:
        """Lead with the place called exactly that over one merely nicknamed so.

        "Covent Garden" is also a local name of the Royal Opera House, which is
        slightly more prominent than the district itself.
        """

        if not ranked or self._names_query(ranked[0], name):
            return
        floor = self.COMPARABLE_IMPORTANCE * _leading_importance(ranked)
        for index, candidate in enumerate(ranked[1:], start=1):
            if (
                float(candidate.get("geocoder_importance") or 0.0) >= floor > 0
            ) and self._names_query(candidate, name):
                ranked.insert(0, ranked.pop(index))
                return

    # -------------------------------------------------------------------------
    def _prefer_locality_point(self, ranked: list[dict[str, Any]]) -> None:
        """Lead with the city's own point rather than its municipality boundary.

        The boundary's centre can be several kilometres from the urban centre.
        Only a point for the same city counts, not another city of that name.
        """

        if not ranked or ranked[0]["selected_result_type"] in _CITY_RESULT_TYPES:
            return
        for index, candidate in enumerate(ranked[1:], start=1):
            is_point = candidate["selected_result_type"] in _CITY_RESULT_TYPES
            if is_point and self._same_named_entity(ranked[0], candidate):
                ranked.insert(0, ranked.pop(index))
                return

    # -------------------------------------------------------------------------
    def _candidate_matches_requested_target(
        self,
        candidate: dict[str, Any],
        *,
        address: str | None,
        expected_location_type: str | None,
    ) -> bool:
        """Require the requested named target to survive geocoder ranking.

        ``address`` is also used for POI names by the location resolver.  The
        provider query may return a child feature that shares only an acronym
        with the requested parent (for example, a shop or parking area).  For
        named POI/address targets, require all non-descriptor target tokens to
        appear in the provider's display name or alternate names.  This keeps
        query variants useful without allowing a nearby partial match to be
        promoted to a verified target.
        """

        expected = str(expected_location_type or "").strip().lower()
        if expected in {"neighborhood", "neighbourhood", "district"}:
            if not self._district_candidate(candidate):
                return False
            target_tokens = [
                token
                for token in self.tokenize(address)
                if token not in self.GENERIC_QUERY_DESCRIPTORS
            ]
            if not target_tokens:
                return False
            candidate_tokens = self.tokenize(self._candidate_text(candidate))
            return self.compute_token_overlap(target_tokens, candidate_tokens) >= 0.8
        if expected not in {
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
            return True
        descriptors = self.GENERIC_QUERY_DESCRIPTORS
        if expected in {"road", "street"}:
            # "M25" is also the number of a station.
            if candidate.get("class") in _NON_ROAD_CLASSES:
                return False
            descriptors = descriptors | _ROAD_DESCRIPTORS
        target_tokens = self.tokenize(address)
        if not target_tokens:
            return False
        target_tokens = [token for token in target_tokens if token not in descriptors]
        if not target_tokens:
            return False
        candidate_tokens = self.tokenize(self._candidate_text(candidate))
        return self.compute_token_overlap(target_tokens, candidate_tokens) >= 0.8

    # -------------------------------------------------------------------------
    def compute_confidence(
        self,
        *,
        data: dict[str, Any],
        address: str | None,
        city: str | None,
        country_name: str | None,
        country_code: str | None,
        query: str,
    ) -> float | None:
        importance_score = self.derive_importance_score(data.get("importance"))
        text_score = self.derive_text_match_score(
            data,
            address=address,
            city=city,
            country_name=country_name,
            country_code=country_code,
            query=query,
        )
        granularity_score = self.derive_granularity_score(
            data.get("class"), data.get("type")
        )
        bounding_box = data.get("boundingbox")
        bbox_score = self.derive_bbox_score(bounding_box) if bounding_box else 0.5
        combined = (
            (importance_score * 0.25)
            + (text_score * 0.45)
            + (granularity_score * 0.2)
            + (bbox_score * 0.1)
        )
        combined = self.apply_quality_boosts(
            combined,
            text_score=text_score,
            granularity_score=granularity_score,
            bbox_score=bbox_score,
            importance_score=importance_score,
            address=address or "",
            data=data,
        )
        if not math.isfinite(combined):
            return None
        if combined < 0.0:
            return 0.0
        if combined > 1.0:
            return 1.0
        return round(combined, 4)

    # -------------------------------------------------------------------------
    def derive_importance_score(self, importance: Any) -> float:
        try:
            value = float(importance)
        except TypeError, ValueError:
            return 0.55
        if value <= 0.0:
            return 0.05
        if value >= 1.0:
            return 1.0
        return max(0.05, min(1.0, value**0.3))

    # -------------------------------------------------------------------------
    def derive_text_match_score(
        self,
        data: dict[str, Any],
        *,
        address: str | None,
        city: str | None,
        country_name: str | None,
        country_code: str | None,
        query: str,
    ) -> float:
        normalized_display = self.normalize_component(str(data.get("display_name", "")))
        display_tokens = normalized_display.split()
        structured_tokens = self.collect_address_tokens(data)
        address_tokens = self.tokenize(address)
        city_tokens = self.tokenize(city)
        query_tokens = self.tokenize(query)
        address_weight = 0.6 if address_tokens else 0.0
        city_weight = 0.25 if city_tokens else 0.0
        country_weight = 0.15 if country_name or country_code else 0.0
        query_weight = 0.1 if query_tokens and not address_tokens else 0.0
        total_weight = address_weight + city_weight + country_weight + query_weight
        if total_weight == 0.0:
            return 0.5
        score = 0.0
        if address_weight:
            display_alignment = self.compute_token_overlap(
                address_tokens, display_tokens
            )
            structured_alignment = self.compute_token_overlap(
                address_tokens, structured_tokens
            )
            if structured_alignment > max(display_alignment, 0.65):
                blended_alignment = (display_alignment * 0.4) + (
                    structured_alignment * 0.6
                )
                score += blended_alignment * address_weight
            else:
                score += display_alignment * address_weight
        if city_weight:
            score += (
                self.compute_city_alignment(city_tokens, data, display_tokens)
                * city_weight
            )
        if country_weight:
            score += (
                self.compute_country_alignment(
                    country_name,
                    country_code,
                    data,
                    normalized_display,
                )
                * country_weight
            )
        if query_weight:
            score += (
                self.compute_token_overlap(query_tokens, display_tokens) * query_weight
            )
        return score / total_weight

    # -------------------------------------------------------------------------
    def derive_granularity_score(self, place_class: Any, place_type: Any) -> float:
        class_name = str(place_class or "").lower()
        type_name = str(place_type or "").lower()
        if class_name == "building":
            return 1.0
        if class_name == "amenity":
            return 0.9
        if class_name == "highway":
            return 0.8
        if class_name == "shop":
            return 0.85
        if class_name == "tourism":
            return 0.75
        if class_name == "railway":
            return 0.7
        if class_name == "place":
            if type_name in {"house", "building", "neighbourhood", "suburb"}:
                return 0.85
            if type_name in {"quarter", "town", "village"}:
                return 0.7
            if type_name in {"city", "municipality"}:
                return 0.65
            if type_name in {"county", "state", "region"}:
                return 0.5
        if class_name in {"boundary", "administrative"}:
            if type_name in {"administrative", "protected_area"}:
                return 0.55
            return 0.45
        if class_name == "natural":
            return 0.35
        if class_name == "landuse":
            return 0.4
        return 0.55

    # -------------------------------------------------------------------------
    def derive_bbox_score(self, bounding_box: Any) -> float:
        if not is_json_array(bounding_box) or len(bounding_box) != 4:
            return 0.5
        try:
            south = float(bounding_box[0])
            north = float(bounding_box[1])
            west = float(bounding_box[2])
            east = float(bounding_box[3])
        except TypeError, ValueError:
            return 0.5
        lat_span = abs(north - south)
        lon_span = abs(east - west)
        if lat_span <= 0.0 or lon_span <= 0.0:
            return 0.6
        area = lat_span * lon_span
        if area <= 0.0001:
            return 1.0
        if area <= 0.0005:
            return 0.85
        if area <= 0.001:
            return 0.75
        if area <= 0.005:
            return 0.6
        if area <= 0.05:
            return 0.5
        return 0.35

    # -------------------------------------------------------------------------
    def tokenize(self, value: str | None) -> list[str]:
        if not value:
            return []
        normalized_value = self.normalize_component(value)
        if not normalized_value:
            return []
        return [token for token in normalized_value.split() if token]

    # -------------------------------------------------------------------------
    def collect_address_tokens(self, data: dict[str, Any]) -> list[str]:
        address_data = data.get("address")
        if not is_json_object(address_data):
            return []
        tokens: list[str] = []
        for key in (
            "house_number",
            "road",
            "pedestrian",
            "footway",
            "residential",
            "neighbourhood",
            "suburb",
            "city",
            "town",
            "village",
            "state",
            "county",
        ):
            value = address_data.get(key)
            if value:
                tokens.extend(self.tokenize(str(value)))
        return tokens

    # -------------------------------------------------------------------------
    def compute_token_overlap(
        self,
        tokens: list[str],
        reference_tokens: list[str],
    ) -> float:
        if not tokens:
            return 0.0
        if not reference_tokens:
            return 0.5
        direct_matches = len(set(tokens) & set(reference_tokens))
        if direct_matches == len(tokens):
            return 1.0
        available_references = list(reference_tokens)
        fuzzy_matches = 0.0
        for token in tokens:
            best_ratio = 0.0
            best_index = -1
            for index, reference in enumerate(available_references):
                ratio = self.compute_similarity_ratio(token, reference)
                if ratio > best_ratio:
                    best_ratio = ratio
                    best_index = index
            if best_ratio >= 0.95:
                fuzzy_matches += 1.0
            elif best_ratio >= 0.7:
                fuzzy_matches += best_ratio
            if best_index >= 0:
                available_references.pop(best_index)
        direct_ratio = direct_matches / len(tokens)
        fuzzy_ratio = fuzzy_matches / len(tokens)
        aggregate_ratio = self.compute_similarity_ratio(
            " ".join(tokens), " ".join(reference_tokens)
        )
        score = max(direct_ratio, fuzzy_ratio, aggregate_ratio)
        if score <= 0.0:
            overlap = self.compute_overlap_ratio(
                " ".join(tokens), " ".join(reference_tokens)
            )
            score = max(score, overlap)
        if score <= 0.0:
            return 0.2
        if score > 1.0:
            return 1.0
        return max(0.2, score)

    # -------------------------------------------------------------------------
    def derive_structured_alignment_score(
        self,
        address: str | None,
        data: dict[str, Any],
    ) -> float:
        address_tokens = self.tokenize(address)
        if not address_tokens:
            return 0.0
        structured_tokens = self.collect_address_tokens(data)
        if not structured_tokens:
            return 0.0
        return self.compute_token_overlap(address_tokens, structured_tokens)

    # -------------------------------------------------------------------------
    def derive_house_number_score(
        self, address: str | None, data: dict[str, Any]
    ) -> float:
        address_tokens = self.tokenize(address)
        number_tokens = [token for token in address_tokens if token.isdigit()]
        if not number_tokens:
            return 0.5
        address_data = data.get("address")
        if not is_json_object(address_data):
            return 0.2
        candidate = address_data.get("house_number")
        if not candidate:
            return 0.2
        normalized_candidate = self.normalize_component(str(candidate))
        if not normalized_candidate:
            return 0.2
        for token in number_tokens:
            if token == normalized_candidate:
                return 1.0
            if self.compute_similarity_ratio(token, normalized_candidate) >= 0.9:
                return 1.0
        return 0.2

    # -------------------------------------------------------------------------
    def apply_quality_boosts(
        self,
        combined: float,
        *,
        text_score: float,
        granularity_score: float,
        bbox_score: float,
        importance_score: float,
        address: str,
        data: dict[str, Any],
    ) -> float:
        adjusted = combined
        structured_score = self.derive_structured_alignment_score(address, data)
        house_score = self.derive_house_number_score(address, data)
        if structured_score >= 0.75 and bbox_score >= 0.85:
            adjusted = max(adjusted, 0.78)
        if structured_score >= 0.85 and house_score >= 0.9:
            adjusted = max(adjusted, 0.86)
        if bbox_score >= 0.95 and granularity_score >= 0.8 and house_score >= 0.9:
            adjusted = max(adjusted, 0.9)
        if text_score >= 0.7 and bbox_score >= 0.85:
            adjusted = max(adjusted, 0.82)
        if importance_score <= 0.1 and structured_score >= 0.9 and bbox_score >= 0.85:
            adjusted = max(adjusted, 0.88)
        return adjusted

    # -------------------------------------------------------------------------
    def compute_city_alignment(
        self,
        city_tokens: list[str],
        data: dict[str, Any],
        display_tokens: list[str],
    ) -> float:
        if not city_tokens:
            return 0.5
        normalized_city = " ".join(city_tokens)
        address_data = data.get("address")
        if not is_json_object(address_data):
            address_data = {}
        for key in (
            "city",
            "town",
            "village",
            "hamlet",
            "municipality",
            "county",
            "state_district",
            "suburb",
        ):
            candidate = address_data.get(key)
            if (
                candidate
                and self.normalize_component(str(candidate)) == normalized_city
            ):
                return 1.0
        display_set = set(display_tokens)
        city_set = set(city_tokens)
        intersection = city_set & display_set
        if intersection:
            return len(intersection) / len(city_set)
        display_string = " ".join(display_tokens)
        similarity = self.compute_similarity_ratio(normalized_city, display_string)
        if similarity > 0.0:
            return max(0.2, min(1.0, similarity))
        overlap = self.compute_overlap_ratio(normalized_city, display_string)
        if overlap <= 0.0:
            return 0.2
        return max(0.2, min(1.0, overlap))

    # -------------------------------------------------------------------------
    def compute_country_alignment(
        self,
        country_name: str | None,
        country_code: str | None,
        data: dict[str, Any],
        normalized_display: str,
    ) -> float:
        address_data = data.get("address")
        if not is_json_object(address_data):
            address_data = {}
        expected_code = (country_code or "").lower()
        result_code = str(address_data.get("country_code", "")).lower()
        if expected_code and result_code:
            if expected_code == result_code:
                return 1.0
            return 0.35
        normalized_country = (
            self.normalize_component(country_name) if country_name else ""
        )
        if normalized_country:
            candidate = address_data.get("country")
            if (
                candidate
                and self.normalize_component(str(candidate)) == normalized_country
            ):
                return 0.9
        if normalized_country and normalized_country in normalized_display:
            return 0.8
        if normalized_country:
            similarity = self.compute_similarity_ratio(
                normalized_country, normalized_display
            )
            if similarity > 0.0:
                return max(0.2, min(1.0, similarity))
            overlap = self.compute_overlap_ratio(normalized_country, normalized_display)
            if overlap <= 0.0:
                return 0.2
            return max(0.2, min(1.0, overlap))
        return 0.5

    # -------------------------------------------------------------------------
    def normalize_component(self, value: str) -> str:
        normalized = unicodedata.normalize("NFKD", value)
        # Drop accents only; non-Latin scripts must keep their letters.
        plain = "".join(char for char in normalized if not unicodedata.combining(char))
        plain = unicodedata.normalize("NFC", plain)  # recompose Hangul syllables
        # Geocoders commonly render acronyms with an interpunctuated form
        # (for example ``E.U.R.``) while the request uses ``EUR``.  Collapse
        # those internal dots before removing the remaining punctuation so
        # raw-span matching remains useful without hardcoding a place name.
        plain = re.sub(r"(?<=\w)\.(?=\w)", "", plain)
        ascii_text = re.sub(r"[\W_]+", " ", plain)
        # "Mount St. Helens" and "Mount Saint Helens" are one name.
        return " ".join(
            "saint" if token == "st" else token for token in ascii_text.lower().split()
        )

    # -------------------------------------------------------------------------
    def compute_similarity_ratio(self, source: str, target: str) -> float:
        normalized_source = self.normalize_component(source)
        normalized_target = self.normalize_component(target)
        if not normalized_source or not normalized_target:
            return 0.0
        if normalized_source == normalized_target:
            return 1.0
        return SequenceMatcher(a=normalized_source, b=normalized_target).ratio()

    # -------------------------------------------------------------------------
    def compute_overlap_ratio(self, source: str, target: str) -> float:
        normalized_source = self.normalize_component(source)
        normalized_target = self.normalize_component(target)
        if not normalized_source or not normalized_target:
            return 0.0
        if normalized_source in normalized_target:
            return len(normalized_source) / len(normalized_target)
        if normalized_target in normalized_source:
            return len(normalized_target) / len(normalized_source)
        return 0.0

    # -------------------------------------------------------------------------
    def resolve_reverse_url(self) -> str:
        normalized = self.base_url.rstrip("/")
        if normalized.endswith(NOMINATIM_SEARCH_PATH):
            base = normalized[: -len(NOMINATIM_SEARCH_PATH)]
            return f"{base}{NOMINATIM_REVERSE_PATH}"
        return f"{normalized}{NOMINATIM_REVERSE_PATH}"

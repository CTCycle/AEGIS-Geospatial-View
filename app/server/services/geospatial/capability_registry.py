from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from functools import cached_property
from typing import Any, Protocol

from server.common.typing import is_json_array, is_json_object, json_array, json_object
from server.domain.geospatial.registry import (
    CapabilityRegistrySnapshot,
    GeospatialManifestSnapshot,
)
from server.domain.agent.capability_domains import CapabilityDomain
from server.domain.agent.decision import ResolvedLocation
from server.services.geospatial.manifest_loader import GeospatialManifestLoader


###############################################################################
class CapabilityArgumentSchemaError(ValueError):
    """Raised when an executable manifest lacks a safe argument schema."""


###############################################################################
class RuntimeEligibility(Protocol):
    # -------------------------------------------------------------------------
    def is_enabled(self, capability_id: str) -> bool: ...

    # -------------------------------------------------------------------------
    def access_available(self, capability_id: str) -> bool: ...

    # -------------------------------------------------------------------------
    def supports_mode(self, capability_id: str, mode: str) -> bool: ...


# Score swing for a manifest whose executionContract.preferred_bbox contains
# (or misses) the resolved location; smaller than one identity match.
PREFERRED_AREA_BONUS = 40.0
# Penalty for imagery-only sources when the request needs computed values:
# larger than a subject match, so any numeric source ranks first, while the
# imagery stays listed for map presentation.
RENDER_ONLY_NUMERIC_PENALTY = 200.0
RESULT_KINDS = frozenset({"vector", "raster", "time_series", "metadata"})
NUMERIC_QUERY_KINDS = frozenset({"numeric", "legend_sampled", "render_only"})


###############################################################################
# These are deliberately small, provider-neutral vocabularies.  They bridge
# the model's semantic route language to the primitive operation and catalog
# terms used by manifests; they are not provider selection rules.
_QUERY_ALIASES: dict[str, set[str]] = {
    "weather": {"weather", "forecast", "meteo"},
    "forecast": {"forecast", "weather", "meteo"},
    "meteo": {"meteo", "weather", "forecast"},
    "landcover": {"landcover", "land", "cover", "vegetation"},
    "vegetation": {"vegetation", "landcover", "land", "cover", "ndvi"},
    "ndvi": {"ndvi", "vegetation", "landcover"},
    "earthquake": {"earthquake", "seismic", "hazard"},
    "earthquakes": {"earthquake", "seismic", "hazard"},
    "seismic": {"seismic", "earthquake", "hazard"},
    "hazard": {"hazard", "earthquake", "seismic", "flood"},
    "hazards": {"hazard", "earthquake", "seismic", "flood"},
    "poi": {"poi", "amenity", "place", "places"},
    "amenity": {"amenity", "poi", "place", "places"},
    "amenities": {"amenity", "poi", "place", "places"},
    "place": {"place", "places", "poi", "amenity"},
    "places": {"place", "places", "poi", "amenity"},
    "infrastructure": {
        "infrastructure",
        "charging",
        "charger",
        "building",
        "buildings",
        "residential",
        "utilities",
    },
    "charging": {"charging", "charger", "infrastructure"},
    "charger": {"charger", "charging", "infrastructure"},
    "building": {"building", "buildings", "residential", "infrastructure"},
    "buildings": {"building", "buildings", "residential", "infrastructure"},
    "worldcover": {"worldcover", "landcover", "land", "cover", "vegetation"},
    "usgs": {"usgs", "earthquake", "hazard", "water", "gauge"},
    "emsc": {"emsc", "earthquake", "seismic", "hazard"},
    "gdacs": {"gdacs", "disaster", "hazard", "alert"},
    "geoboundaries": {"geoboundaries", "boundary", "administrative", "region"},
    "jrc": {"jrc", "surface", "water", "hydrology"},
}

# Extremum, aggregation and spelling variants a query and a manifest may spell
# differently ("max", "highest" and "peak" all mean "maximum").  Both sides are
# canonicalised, so a manifest declaring "maximum temperature" matches any
# spelling without enumerating phrases.
_MODIFIER_SYNONYMS: dict[str, str] = {
    "max": "maximum",
    "highest": "maximum",
    "peak": "maximum",
    "min": "minimum",
    "lowest": "minimum",
    "avg": "average",
    "mean": "average",
    "colour": "color",
}


def _canonical_modifier(token: str) -> str:
    return _MODIFIER_SYNONYMS.get(token) or token


_GENERIC_QUERY_TOKENS = {
    "a",
    "an",
    "and",
    "data",
    "dataset",
    "datasets",
    "information",
    "layer",
    "map",
    "of",
    "on",
    "source",
    "sources",
    "the",
    "to",
    "with",
}

# These aliases are intentionally narrower than ``_QUERY_ALIASES``.  The
# latter expands primitive operation vocabulary; using it while indexing
# manifest text turns an airport's ``infrastructure`` capability into a
# residential/building match, for example.  Routing aliases describe the
# semantic subject the user asked for instead of widening the catalog entry.
_ROUTING_QUERY_ALIASES: dict[str, set[str]] = {
    "weather": {"weather"},
    "meteo": {"weather"},
    "forecast": {"weather"},
    "vegetation": {"vegetation"},
    "landcover": {"landcover"},
    "ndvi": {"vegetation", "ndvi"},
    "esa": {"esa"},
    "modis": {"modis"},
    "worldcover": {"worldcover"},
    "earthquake": {"earthquake"},
    "earthquakes": {"earthquake"},
    "seismic": {"earthquake"},
    "hazard": {"hazard"},
    "hazards": {"hazard"},
    "usgs": {"usgs"},
    "emsc": {"emsc"},
    "poi": {"poi"},
    "amenity": {"poi"},
    "amenities": {"poi"},
    "place": {"poi"},
    "places": {"poi"},
    "residential": {"residential"},
    "building": {"building"},
    "buildings": {"building"},
    "housing": {"residential"},
    "house": {"residential"},
    "houses": {"residential"},
    "home": {"residential"},
    "homes": {"residential"},
    "demographic": {"demographics"},
    "demographics": {"demographics"},
    "population": {"demographics"},
    "infrastructure": {"infrastructure"},
    "ev": {"ev"},
    "electric": {"electric"},
    "charging": {"charging"},
    "charger": {"charging"},
    "airport": {"airport"},
    "airports": {"airport"},
    "road": {"road"},
    "roads": {"road"},
    "roadway": {"road"},
    "roadways": {"road"},
    "transit": {"transit"},
    "transport": {"transit"},
    "transportation": {"transit"},
    "utility": {"utilities"},
    "utilities": {"utilities"},
    "electricity": {"utilities"},
    "power": {"utilities"},
}

_ROUTING_QUERY_PHRASES: tuple[tuple[str, set[str]], ...] = (
    ("modis ndvi", {"modis", "ndvi", "vegetation"}),
    ("modis vegetation", {"modis", "vegetation"}),
    ("modis land cover", {"modis", "landcover"}),
    ("air quality forecast", {"air_quality"}),
    ("air quality", {"air_quality"}),
    ("residential building footprints", {"residential_buildings"}),
    ("residential buildings", {"residential_buildings"}),
    ("residential building", {"residential_buildings"}),
    ("residential structures", {"residential_buildings"}),
    ("building footprints", {"building"}),
    ("census demographics", {"census_demographics"}),
    ("usgs earthquakes", {"usgs_hazard"}),
    ("usgs earthquake", {"usgs_hazard"}),
    ("usgs hazards", {"usgs_hazard"}),
    ("ev charging stations", {"ev_charging"}),
    ("electric vehicle charging", {"ev_charging"}),
    ("ev charging", {"ev_charging"}),
    ("points of interest", {"poi"}),
    ("point of interest", {"poi"}),
    ("nearby amenities", {"poi"}),
    ("nearby places", {"poi"}),
    ("weather forecast", {"weather"}),
    ("pvgis solar potential", {"pvgis", "solar"}),
    ("solar irradiance estimate", {"solar"}),
    ("photovoltaic potential", {"solar"}),
    ("solar power", {"solar"}),
    ("solar electricity", {"solar"}),
    ("european space agency", {"esa"}),
    ("world cover", {"worldcover"}),
    ("public transportation", {"transit"}),
    ("public transport", {"transit"}),
    ("land cover", {"landcover"}),
)

_ROUTING_CONTEXT_TOKENS = _GENERIC_QUERY_TOKENS | {
    "around",
    "activity",
    "at",
    "check",
    "catalog",
    "condition",
    "conditions",
    "current",
    "display",
    "event",
    "events",
    "find",
    "from",
    "get",
    "in",
    "index",
    "latest",
    "last",
    "live",
    "measurement",
    "measurements",
    "near",
    "nearby",
    "now",
    "over",
    "past",
    "reading",
    "readings",
    "recent",
    "retrieve",
    "search",
    "show",
    "today",
    "tomorrow",
    "yesterday",
    "tonight",
    "daily",
    "day",
    "days",
    "hourly",
    "hours",
    "weekly",
    "week",
    "weeks",
    "monthly",
    "month",
    "months",
    "upcoming",
    "vehicle",
    "vehicles",
    "visualize",
    # "Magnitude 4.5 or greater" states a filter, not a subject.
    "above",
    "below",
    "between",
    "greater",
    "higher",
    "least",
    "less",
    "lower",
    "more",
    "or",
    "than",
}

_ROUTING_CANONICAL_TERMS = {
    term for aliases in _ROUTING_QUERY_ALIASES.values() for term in aliases
}
_ROUTING_CANONICAL_TERMS.update(
    term for _, aliases in _ROUTING_QUERY_PHRASES for term in aliases
)


###############################################################################
def normalized_execution_contract(capability: dict[str, Any]) -> dict[str, Any]:
    """Return the explicit schema-v2 execution semantics for a capability.

    Routing metadata is part of the manifest contract.  The registry must not
    infer executable behavior from capability kind, geometry, or free-text
    descriptions: an incomplete manifest is rejected from the executable
    shortlist instead of silently acquiring a second routing contract.
    """

    metadata = json_object(capability.get("metadata"))
    raw_value: object = capability.get("executionContract")
    if raw_value is None:
        raw_value = capability.get("execution_contract")
    if raw_value is None:
        raw_value = metadata.get("execution_contract")
    raw = json_object(raw_value)

    list_fields = (
        "supported_operations",
        "supported_scope_kinds",
        "temporal_modes",
        "temporal_windows",
        "supported_aggregations",
        "required_inputs",
        "limitations",
        "fallback_ids",
    )
    contract: dict[str, Any] = {
        field: [str(item).strip() for item in raw.get(field, []) if str(item).strip()]
        if isinstance(raw.get(field), list)
        else []
        for field in list_fields
    }
    contract["output_geometry_type"] = (
        str(raw.get("output_geometry_type")).strip()
        if raw.get("output_geometry_type") is not None
        else None
    )
    render_support = str(raw.get("render_support") or "none").strip().casefold()
    contract["render_support"] = (
        render_support
        if render_support in {"vector", "raster", "metadata_only", "none"}
        else "none"
    )
    contract["coverage"] = (
        str(raw.get("coverage")).strip() if raw.get("coverage") is not None else None
    )
    preferred = [
        float(value)
        for value in json_array(raw.get("preferred_bbox"))
        if isinstance(value, int | float)
    ]
    contract["preferred_bbox"] = preferred if len(preferred) == 4 else None
    contract["result_kind"], contract["numeric_query"] = _result_semantics(
        raw, contract["render_support"], metadata
    )
    contract["threshold_filters"] = [
        {
            "filter": str(item["filter"]).strip(),
            "bound": str(item["bound"]).strip(),
            "terms": [
                str(term).strip().casefold() for term in json_array(item.get("terms"))
            ],
        }
        for item in (
            json_object(value) for value in json_array(raw.get("threshold_filters"))
        )
        if str(item.get("filter") or "").strip()
        and item.get("bound") in {"minimum", "maximum"}
        and json_array(item.get("terms"))
    ]
    # Metrics a capped query can be ordered by, largest first, so a ranking
    # ("the strongest") is taken over the whole result, not its newest page.
    contract["rank_orderings"] = [
        str(value).strip()
        for value in json_array(raw.get("rank_orderings"))
        if str(value).strip()
    ]
    return contract


###############################################################################
def _result_semantics(
    raw: dict[str, Any], render_support: str, metadata: dict[str, Any]
) -> tuple[str, str]:
    """Declared result kind and numeric eligibility, else their safe defaults.

    Raster imagery is never numerically queryable by default: it is
    ``legend_sampled`` only when a legend maps its colours to values, and
    ``render_only`` otherwise.
    """

    declared_kind = str(raw.get("result_kind") or "").strip().casefold()
    declared_numeric = str(raw.get("numeric_query") or "").strip().casefold()
    default_kind = {"vector": "vector", "raster": "raster"}.get(
        render_support, "metadata"
    )
    if render_support == "raster":
        default_numeric = (
            "legend_sampled"
            if is_json_object(metadata.get("legend"))
            else "render_only"
        )
    else:
        default_numeric = "numeric"
    return (
        declared_kind if declared_kind in RESULT_KINDS else default_kind,
        declared_numeric
        if declared_numeric in NUMERIC_QUERY_KINDS
        else default_numeric,
    )


###############################################################################
def capability_argument_schema(capability: dict[str, Any]) -> dict[str, Any]:
    """Return the canonical bounded argument schema for one manifest entry."""

    metadata = json_object(capability.get("metadata"))
    schema = metadata.get("parameters_json_schema") or metadata.get("argument_schema")
    if is_json_object(schema):
        return dict(schema)
    if capability.get("source_path") or capability.get("source_filename"):
        string_value = {"type": "string", "minLength": 1}
        return {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "latitude": {"type": "number", "minimum": -90, "maximum": 90},
                "longitude": {"type": "number", "minimum": -180, "maximum": 180},
                "location": string_value,
                "location_text": string_value,
                "address": string_value,
                "city": string_value,
                "country": string_value,
                "query": string_value,
                "target_id": string_value,
                "location_ref": string_value,
                "location_refs": {
                    "type": "array",
                    "items": string_value,
                    "maxItems": 16,
                },
                "bbox": {
                    "type": "array",
                    "items": {"type": "number"},
                    "minItems": 4,
                    "maxItems": 4,
                },
                "radius_m": {"type": "number", "exclusiveMinimum": 0},
                "radius_km": {"type": "number", "exclusiveMinimum": 0},
                "limit": {"type": "integer", "minimum": 1, "maximum": 10000},
                "requested_attributes": {
                    "type": "array",
                    "items": string_value,
                    "maxItems": 32,
                },
                "poi_categories": {
                    "type": "array",
                    "items": string_value,
                    "maxItems": 64,
                },
                "categories": {
                    "type": "array",
                    "items": string_value,
                    "maxItems": 64,
                },
                "temporal_mode": string_value,
                "time": string_value,
                "reference_time_iso": string_value,
                "start_time_iso": string_value,
                "end_time_iso": string_value,
                "temporal_granularity": string_value,
                "aggregation": string_value,
                "viewport": {"type": "object"},
                "basemap": string_value,
                "scope": string_value,
                "show_marker": {"type": "boolean"},
                "show_label": {"type": "boolean"},
            },
        }
    capability_id = str(capability.get("id") or "unknown")
    raise CapabilityArgumentSchemaError(
        f"Capability '{capability_id}' does not declare an executable argument schema."
    )


###############################################################################
class CapabilityRegistry:
    # -------------------------------------------------------------------------
    def __init__(
        self, *, manifest_loader: GeospatialManifestLoader | None = None
    ) -> None:
        loader = manifest_loader or GeospatialManifestLoader()
        self.catalog_snapshot = GeospatialManifestSnapshot.from_payload(
            loader.load_all()
        )
        self._snapshot = CapabilityRegistrySnapshot(
            providers=list(self.catalog_snapshot.providers),
            basemaps=list(self.catalog_snapshot.basemaps),
            overlays=list(self.catalog_snapshot.overlays),
            cameras=list(self.catalog_snapshot.cameras),
            transit=list(self.catalog_snapshot.transit),
            tools=list(self.catalog_snapshot.tools),
        )

    # -------------------------------------------------------------------------
    @classmethod
    def from_catalog_snapshot(
        cls, snapshot: GeospatialManifestSnapshot
    ) -> "CapabilityRegistry":
        registry = cls.__new__(cls)
        registry.catalog_snapshot = snapshot
        registry._snapshot = CapabilityRegistrySnapshot(
            providers=list(snapshot.providers),
            basemaps=list(snapshot.basemaps),
            overlays=list(snapshot.overlays),
            cameras=list(snapshot.cameras),
            transit=list(snapshot.transit),
            tools=list(snapshot.tools),
        )
        return registry

    # -------------------------------------------------------------------------
    @property
    def snapshot(self) -> CapabilityRegistrySnapshot:
        return self._snapshot

    # -------------------------------------------------------------------------
    def mentions_capability(self, text: str) -> bool:
        """Return whether the text uses a word a catalog entry is named or tagged by."""

        return bool(_raw_query_tokens([text]).intersection(self._capability_terms))

    # -------------------------------------------------------------------------
    def unavailable_matches(
        self,
        constraints: dict[str, Any],
        runtime_registry: RuntimeEligibility,
        *,
        limit: int = 3,
    ) -> list[dict[str, str]]:
        """Name entries the same shortlist would return but runtime gating hides."""

        ungated_constraints: dict[str, Any] = {
            **constraints,
            "runtime_registry": _UngatedRuntime(runtime_registry),
            "limit": 12,
        }
        ungated = self.shortlist(**ungated_constraints)
        matches: list[dict[str, str]] = []
        for item in ungated:
            capability_id = str(item.get("id") or "").strip()
            if not runtime_registry.is_enabled(capability_id):
                reason = "disabled in Settings"
            elif not runtime_registry.access_available(capability_id):
                # Runtime registries that explain access state name the real
                # cause (for example an ingestion-only source).
                access_reason = getattr(runtime_registry, "access_reason", None)
                reason = (
                    str(access_reason(capability_id) or "").strip()
                    if callable(access_reason)
                    else ""
                ) or "missing a required credential"
            else:
                continue
            matches.append({"capability_id": capability_id, "reason": reason})
            if len(matches) >= limit:
                break
        return matches

    # -------------------------------------------------------------------------
    def names_catalog_entry(self, text: str) -> bool:
        """Return whether the text is a catalog layer, product or dataset name.

        Names and ids are capability references.  A multi-word reference
        qualifies when every word belongs to one entry's id, name or layer
        title, or when consecutive words spell one out in full ("SRTM Color
        Index elevation relief"); a single word qualifies only as an exact id.
        """

        words = [
            word
            for word in re.findall(r"[a-z0-9]+", text.casefold())
            if word not in _GENERIC_QUERY_TOKENS
        ]
        if not words:
            return False
        spelled = {
            "".join(words[start:end])
            for start in range(len(words))
            for end in range(start + 2, len(words) + 1)
        } | {"".join(words)}
        for identifiers, terms in self._catalog_identities:
            if spelled & identifiers:
                return True
            if len(words) >= 2 and set(words) <= terms:
                return True
        return False

    # -------------------------------------------------------------------------
    @cached_property
    def _catalog_identities(self) -> tuple[tuple[frozenset[str], frozenset[str]], ...]:
        snapshot = self._ensure_snapshot()
        identities: list[tuple[frozenset[str], frozenset[str]]] = []
        for item in (
            *snapshot.overlays,
            *snapshot.cameras,
            *snapshot.transit,
            *snapshot.tools,
        ):
            metadata = json_object(item.get("metadata"))
            names = [
                item.get("id"),
                item.get("name"),
                metadata.get("label"),
                metadata.get("layer_id"),
            ]
            compacts = {
                "".join(re.findall(r"[a-z0-9]+", str(name).casefold()))
                for name in names
                if name
            }
            terms = {
                word
                for name in names
                for word in re.findall(r"[a-z0-9]+", str(name or "").casefold())
            }
            identities.append((frozenset(compacts), frozenset(terms)))
        return tuple(identities)

    # -------------------------------------------------------------------------
    def unserved_source_names(
        self, text: str, capability_ids: Sequence[str]
    ) -> list[str]:
        """Source or product names in ``text`` that none of the run's capabilities is.

        "MODIS true color" answered from the VIIRS layer names MODIS, which
        identifies another entry for the same specific purpose (true color)
        that did not run. Only entries sharing an executed capability's most
        specific tag count, so "NASA" never contrasts a fire layer with true
        color imagery, and a word any executed capability carries is served.
        """

        snapshot = self._ensure_snapshot()
        entries = [
            *snapshot.overlays,
            *snapshot.cameras,
            *snapshot.transit,
            *snapshot.tools,
        ]
        executed = [item for item in entries if item.get("id") in set(capability_ids)]
        if not executed:
            return []
        tag_counts: dict[str, int] = {}
        for item in entries:
            for tag in _entry_tags(item):
                tag_counts[tag] = tag_counts.get(tag, 0) + 1
        said = set(re.findall(r"[a-z0-9]+", text.casefold()))
        served = {word for item in executed for word in _source_words(item)}
        named: set[str] = set()
        for item in executed:
            tags = _entry_tags(item)
            if not tags:
                continue
            rarest = min(tag_counts[tag] for tag in tags)
            specific = {tag for tag in tags if tag_counts[tag] == rarest}
            for sibling in entries:
                if sibling in executed or not specific & _entry_tags(sibling):
                    continue
                named |= (said & _source_words(sibling)) - served
        return sorted(named)

    # -------------------------------------------------------------------------
    def names_over(self, text: str, capability_id: str, other_id: str) -> bool:
        """Whether ``text`` names ``capability_id`` by a word ``other_id`` lacks.

        "VIIRS true color" picks VIIRS over MODIS; "NASA GIBS true color"
        names their shared provider and picks neither.
        """

        entry = self.get_capability(capability_id)
        other = self.get_capability(other_id)
        if entry is None or other is None:
            return False
        said = set(re.findall(r"[a-z0-9]+", text.casefold()))
        return bool(said & (_source_words(entry) - _source_words(other)))

    # -------------------------------------------------------------------------
    def requests_catalog_entities(self, text: str) -> bool:
        """Return whether the text asks for several things a data source provides.

        A plural catalog noun ("airports", "schools", "earthquakes") asks for
        provider records, never only for a viewport.  Basemap vocabulary and
        multi-word proper names ("the Rocky Mountains") are not entity requests.
        """

        words = re.findall(r"[^\W\d_]+", text)
        for index, word in enumerate(words):
            token = word.casefold()
            if len(token) <= 3 or not token.endswith("s"):
                continue
            if index > 1 and word[:1].isupper() and words[index - 1][:1].isupper():
                continue
            if _raw_query_tokens([token]).intersection(self._data_capability_terms):
                return True
        return False

    # -------------------------------------------------------------------------
    @cached_property
    def _capability_terms(self) -> frozenset[str]:
        # Narrower than the full searchable text: descriptions and examples
        # mention place names, while names, intent tags and keywords name what
        # a capability shows.

        snapshot = self._ensure_snapshot()
        return frozenset(
            self._entry_terms(
                (
                    *snapshot.basemaps,
                    *snapshot.overlays,
                    *snapshot.cameras,
                    *snapshot.transit,
                    *snapshot.tools,
                )
            ).difference(_ROUTING_CONTEXT_TOKENS)
        )

    # -------------------------------------------------------------------------
    @cached_property
    def _data_capability_terms(self) -> frozenset[str]:
        snapshot = self._ensure_snapshot()
        data_terms = self._entry_terms(
            (*snapshot.overlays, *snapshot.cameras, *snapshot.transit, *snapshot.tools)
        )
        return frozenset(
            data_terms.difference(
                self._entry_terms(snapshot.basemaps), _ROUTING_CONTEXT_TOKENS
            )
        )

    # -------------------------------------------------------------------------
    @staticmethod
    def _entry_terms(items: Sequence[dict[str, Any]]) -> set[str]:
        terms: set[str] = set()
        for item in items:
            agentic_use = json_object(item.get("agenticUse"))
            metadata = json_object(item.get("metadata"))
            terms.update(
                _raw_query_tokens(
                    [
                        item.get("id"),
                        item.get("name"),
                        agentic_use.get("intentTags"),
                        metadata.get("keywords"),
                        metadata.get("supported_categories"),
                        metadata.get("action_tags"),
                    ]
                )
            )
        return terms

    # -------------------------------------------------------------------------
    def _ensure_snapshot(self) -> CapabilityRegistrySnapshot:
        return self._snapshot

    # -------------------------------------------------------------------------
    def list_basemaps(self) -> list[dict[str, Any]]:
        return list(self._ensure_snapshot().basemaps)

    # -------------------------------------------------------------------------
    def list_overlays(self) -> list[dict[str, Any]]:
        return list(self._ensure_snapshot().overlays)

    # -------------------------------------------------------------------------
    def list_cameras(self) -> list[dict[str, Any]]:
        return list(self._ensure_snapshot().cameras)

    # -------------------------------------------------------------------------
    def list_transit(self) -> list[dict[str, Any]]:
        return list(self._ensure_snapshot().transit)

    # -------------------------------------------------------------------------
    def list_tools(self) -> list[dict[str, Any]]:
        return list(self._ensure_snapshot().tools)

    # -------------------------------------------------------------------------
    def list_capabilities(self) -> list[dict[str, Any]]:
        snapshot = self._ensure_snapshot()
        return [
            *snapshot.basemaps,
            *snapshot.overlays,
            *snapshot.cameras,
            *snapshot.transit,
            *snapshot.tools,
        ]

    # -------------------------------------------------------------------------
    def covered_queries(self, capability_id: str, queries: Sequence[str]) -> list[str]:
        """Return the requested queries this capability's manifest can serve."""

        capability = self.get_capability(capability_id)
        if capability is None:
            return []
        searchable = _searchable_text(capability)
        return [
            query
            for query in queries
            if _raw_query_tokens([query])
            .difference(_ROUTING_CONTEXT_TOKENS)
            .intersection(searchable)
        ]

    # -------------------------------------------------------------------------
    def servable_queries(
        self,
        queries: Sequence[str],
        *,
        runtime_registry: RuntimeEligibility | None = None,
        excluded_ids: Collection[str] = (),
    ) -> list[str]:
        """Return the queries at least one catalog capability could cover.

        A paraphrase no manifest names ("sky clarity viewing conditions")
        can never be satisfied, so it must not become an obligation. With a
        runtime registry only enabled, accessible capabilities outside
        ``excluded_ids`` count: the ones a run could still execute.
        """

        snapshot = self._ensure_snapshot()
        searchable = [
            _searchable_text(item)
            for collection in (
                snapshot.overlays,
                snapshot.cameras,
                snapshot.transit,
                snapshot.tools,
            )
            for item in collection
            if (capability_id := str(item.get("id") or "")) not in excluded_ids
            and (
                runtime_registry is None
                or (
                    runtime_registry.is_enabled(capability_id)
                    and runtime_registry.access_available(capability_id)
                )
            )
        ]
        return [
            query
            for query in queries
            if (
                tokens := _raw_query_tokens([query]).difference(_ROUTING_CONTEXT_TOKENS)
            )
            and any(tokens.intersection(terms) for terms in searchable)
        ]

    # -------------------------------------------------------------------------
    def get_capability(self, capability_id: str) -> dict[str, Any] | None:
        normalized = str(capability_id).strip()
        if not normalized:
            return None
        snapshot = self._ensure_snapshot()
        for collection in (
            snapshot.basemaps,
            snapshot.overlays,
            snapshot.cameras,
            snapshot.transit,
            snapshot.tools,
        ):
            for item in collection:
                if str(item.get("id") or "") == normalized:
                    return dict(item)
        return None

    # -------------------------------------------------------------------------
    def execution_contract(self, capability_id: str) -> dict[str, Any]:
        """Return normalized provider-neutral facts for deterministic routing."""

        capability = self.get_capability(capability_id) or {}
        return normalized_execution_contract(capability)

    # -------------------------------------------------------------------------
    def argument_schema(self, capability_id: str) -> dict[str, Any]:
        capability = self.get_capability(capability_id)
        if capability is None:
            raise CapabilityArgumentSchemaError(
                f"Unknown geospatial capability '{capability_id}'."
            )
        return capability_argument_schema(capability)

    # -------------------------------------------------------------------------
    def shortlist(
        self,
        *,
        domains: set[CapabilityDomain],
        queries: list[str],
        explicit_ids: list[str],
        runtime_registry: RuntimeEligibility,
        limit: int | None = 12,
        operation: str | None = None,
        scope_kind: str | None = None,
        temporal_mode: str | None = None,
        temporal_granularity: str | None = None,
        has_explicit_time_range: bool = False,
        requires_render: bool = False,
        requires_numeric: bool = False,
        location: ResolvedLocation | None = None,
    ) -> list[dict[str, Any]]:
        """Return eligible routing candidates without selecting final tools.

        ``agenticUse.domains`` is the authoritative routing contract.  The
        shortlist leaves final capability choice and all execution arguments
        to the model/tool boundary.
        """

        # Inventory discovery paginates the complete ranked catalog at its
        # handler boundary. Ordinary routing remains a bounded shortlist.
        bounded_limit = max(1, min(int(limit), 50)) if limit is not None else None
        normalized_queries = _query_tokens(queries)
        raw_query_terms = _raw_query_tokens(queries)
        meaningful_queries = raw_query_terms.difference(_ROUTING_CONTEXT_TOKENS)
        routing_query_terms, has_routing_alias = _routing_query_terms(queries)
        normalized_explicit = [
            str(value).strip() for value in explicit_ids if str(value).strip()
        ]
        requested_domains = set(domains)
        if CapabilityDomain.SPATIAL_ANALYSIS in requested_domains:
            # Analysis ("regions clipped to quake buffers") runs on retrieved
            # records, so the sources that retrieve them are its inputs.
            requested_domains.add(CapabilityDomain.DATA_RETRIEVAL)
        candidates: list[dict[str, Any]] = []
        strong_semantic_candidate_ids: set[str] = set()
        subject_candidate_ids: set[str] = set()
        snapshot = self._ensure_snapshot()
        entries = (
            *snapshot.basemaps,
            *snapshot.overlays,
            *snapshot.cameras,
            *snapshot.transit,
            *snapshot.tools,
        )
        # A query no catalog entry matches word for word ("MODIS active fire
        # satellite layer") is served by the entries covering most of it.
        loose_queries = [
            query
            for query in queries
            if has_routing_alias
            and not any(_routing_variant_matches(entry, [query]) for entry in entries)
        ]
        for item in entries:
            capability_id = str(item.get("id") or "").strip()
            if not capability_id:
                continue
            if not runtime_registry.is_enabled(capability_id):
                continue
            if not runtime_registry.access_available(capability_id):
                continue
            if not _has_explicit_execution_contract(item):
                continue
            declared_domains = _declared_domains(item)
            if requested_domains and not declared_domains.intersection(
                requested_domains
            ):
                continue
            contract = normalized_execution_contract(item)
            if not _contract_supports(
                contract,
                operation=operation,
                scope_kind=scope_kind,
                temporal_mode=temporal_mode,
                temporal_granularity=temporal_granularity,
                has_explicit_time_range=has_explicit_time_range,
                requires_render=requires_render
                and _has_explicit_execution_contract(item),
            ):
                continue
            if requires_render and not runtime_registry.supports_mode(
                capability_id, "map"
            ):
                continue
            if _avoid_when_conflicts(item, normalized_queries, location):
                continue
            if location is not None and not coverage_matches(
                str(contract.get("coverage") or item.get("coverage") or ""),
                location,
            ):
                continue
            searchable = _searchable_text(item)
            matched_queries = meaningful_queries.intersection(searchable)
            routing_searchable = _routing_searchable_text(item)
            semantic_matches = routing_query_terms.intersection(routing_searchable)
            explicit_index = (
                normalized_explicit.index(capability_id)
                if capability_id in normalized_explicit
                else None
            )
            if (
                normalized_explicit
                and explicit_index is None
                and not normalized_queries
            ):
                continue
            if (
                raw_query_terms
                and not meaningful_queries
                and not routing_query_terms
                and explicit_index is None
            ):
                continue
            # A semantic query is a contract, not a hint.  Without at least
            # one meaningful match, a broad domain score must not substitute an
            # unrelated provider or dataset.  Explicit IDs remain authoritative
            # and are allowed through the normal runtime/contract checks.
            if (
                has_routing_alias
                and routing_query_terms
                and explicit_index is None
                and not _routing_variant_matches(item, queries)
                and not _covers_most_of_query(item, loose_queries)
            ):
                continue
            if (
                not has_routing_alias
                and meaningful_queries
                and explicit_index is None
                and not matched_queries
            ):
                continue
            if has_routing_alias and routing_query_terms:
                if _routing_variant_matches(
                    item, queries, include_hints=False
                ) or _covers_most_of_query(item, loose_queries):
                    strong_semantic_candidate_ids.add(capability_id)
            identity_matches = meaningful_queries.intersection(
                _identity_searchable_text(item)
            )
            if not has_routing_alias and _names_subject(
                meaningful_queries, _subject_terms(item)
            ):
                subject_candidate_ids.add(capability_id)
            score = (
                1000.0 - float(explicit_index) if explicit_index is not None else 0.0
            )
            score += (
                float(len(declared_domains.intersection(requested_domains))) * 100.0
            )
            score += float(len(matched_queries) * 10)
            # Direct capability identity is stronger evidence than a broad
            # planner hint.  Keep hinted capabilities eligible, but do not let
            # a generic domain/hint match outrank a manifest whose declared
            # capability is the requested subject.
            score += float(len(identity_matches) * 120)
            # A declared variable ("maximum temperature", "cloud cover") is a
            # direct statement of what the capability measures.
            score += float(
                len(meaningful_queries.intersection(_variable_terms(item))) * 90
            )
            score += float(len(semantic_matches) * 60)
            if capability_id.casefold() in {
                item.casefold() for item in normalized_queries
            }:
                score += 50.0
            score += _preferred_area_bonus(contract, location)
            if requires_numeric and contract["numeric_query"] == "render_only":
                score -= RENDER_ONLY_NUMERIC_PENALTY
            candidate = dict(item)
            candidate["routing_score"] = score
            candidate["routing_query_matches"] = sorted(matched_queries)
            candidate["routing_identity_matches"] = sorted(identity_matches)
            candidate["routing_semantic_matches"] = sorted(semantic_matches)
            candidate["routing_domains"] = sorted(
                domain.value for domain in declared_domains
            )
            candidate["routing_contract"] = contract
            candidate["runtime_eligible"] = True
            candidate["runtime_render_ready"] = (
                runtime_registry.supports_mode(capability_id, "map")
                if requires_render
                else None
            )
            candidates.append(candidate)

        # Planner hints are valid fallback evidence, but an explicit catalog
        # subject should outrank a broad hint-only capability.  This prevents a
        # context layer such as weather radar or satellite imagery from
        # displacing the direct executable subject when one is available.
        if has_routing_alias and routing_query_terms and strong_semantic_candidate_ids:
            candidates = [
                candidate
                for candidate in candidates
                if str(candidate.get("id") or "") in strong_semantic_candidate_ids
                or str(candidate.get("id") or "") in normalized_explicit
            ]

        # A term in a curated subject field (name, keywords, tags, variables)
        # names what a capability provides; a term that only occurs in its
        # descriptive prose ("rainfall hotspot identification") does not.
        # Once any candidate matches the request's subject, prose-only matches
        # are unrelated phenomena and are not offered.
        if subject_candidate_ids and not has_routing_alias:
            candidates = [
                candidate
                for candidate in candidates
                if str(candidate.get("id") or "") in subject_candidate_ids
                or str(candidate.get("id") or "") in normalized_explicit
            ]

        candidates.sort(
            key=lambda item: (
                -float(item.get("routing_score") or 0.0),
                str(item.get("id") or ""),
            )
        )
        return candidates[:bounded_limit]


###############################################################################
def _preferred_area_bonus(
    contract: dict[str, Any], location: ResolvedLocation | None
) -> float:
    """Rank a regional source above a global equivalent only inside its area."""

    preferred = contract.get("preferred_bbox")
    if not preferred:
        return 0.0
    west, south, east, north = preferred
    inside = (
        location is not None
        and west <= location.longitude <= east
        and south <= location.latitude <= north
    )
    return PREFERRED_AREA_BONUS if inside else -PREFERRED_AREA_BONUS


###############################################################################
def _contract_supports(
    contract: dict[str, Any],
    *,
    operation: str | None,
    scope_kind: str | None,
    temporal_mode: str | None,
    temporal_granularity: str | None,
    has_explicit_time_range: bool,
    requires_render: bool,
) -> bool:
    """Apply deterministic execution compatibility before relevance scoring."""

    normalized_operation = str(operation or "").strip().casefold()
    operations = {
        str(item).strip().casefold()
        for item in contract.get("supported_operations", [])
        if str(item).strip()
    }
    operation_candidates = _operation_candidates(normalized_operation)
    if (
        operation_candidates
        and operations
        and not operation_candidates.intersection(operations)
    ):
        return False

    normalized_scope = str(scope_kind or "").strip().casefold()
    scopes = {
        str(item).strip().casefold()
        for item in contract.get("supported_scope_kinds", [])
        if str(item).strip()
    }
    # A point-valued source answers "around <place>" for that place: a radius
    # request is served by any source that supports radius or a point query.
    if normalized_scope == "radius" and "point" in scopes:
        scopes.add("radius")
    if normalized_scope and scopes and normalized_scope not in scopes:
        return False

    normalized_temporal = str(temporal_mode or "").strip().casefold()
    normalized_granularity = str(temporal_granularity or "").strip().casefold()
    # Models commonly describe a live/recent observation feed as "historical"
    # because its events happened in the immediate past.  Without an explicit
    # date boundary, recent/latest intent is compatible with a current feed;
    # dated historical requests remain strict.
    if (
        normalized_temporal == "historical"
        and not has_explicit_time_range
        and normalized_granularity
        in {"current", "latest", "live", "near_real_time", "recent"}
    ):
        normalized_temporal = "current"
    temporal_modes = {
        str(item).strip().casefold()
        for item in contract.get("temporal_modes", [])
        if str(item).strip()
    }
    if (
        normalized_temporal
        and temporal_modes
        and normalized_temporal not in temporal_modes
    ):
        return False

    if requires_render and str(contract.get("render_support") or "none") in {
        "none",
        "metadata_only",
    }:
        return False
    return True


###############################################################################
def _operation_candidates(operation: str) -> set[str]:
    """Map compound user-semantic operations to manifest primitives."""

    if not operation:
        return set()
    aliases: dict[str, set[str]] = {
        "display": {"show", "overlay"},
        "add_layer": {"show", "overlay"},
        "find": {"search", "near", "within_distance"},
        "get": {"search", "show", "inspect"},
        "locate": {"search", "near", "show"},
        "map": {"show", "overlay"},
        "render": {"show", "overlay"},
        "retrieve": {"search", "show", "inspect", "overlay", "forecast"},
        # Comparing places is a retrieval per target; no manifest declares it.
        "compare": {"search", "show", "inspect", "overlay", "forecast"},
        # Counting or listing records is a retrieval; the count is derived.
        "count": {"search", "show", "inspect"},
        "list": {"search", "show", "inspect"},
        "estimate": {"show", "inspect"},
        # Reading data as text is a retrieval; the prompt names it "inspect".
        "inspect": {"search", "show"},
        "visualize": {"show", "overlay"},
        "weather": {"forecast", "show", "inspect"},
        "forecast": {"forecast", "show", "inspect"},
        "land": {"overlay", "show", "inspect"},
        "cover": {"overlay", "show", "inspect"},
        "landcover": {"overlay", "show", "inspect"},
        "vegetation": {"overlay", "show", "inspect"},
        "hazard": {"search", "near", "around", "show", "inspect"},
        "earthquake": {"search", "near", "around", "show", "inspect"},
        "seismic": {"search", "near", "around", "show", "inspect"},
        "poi": {"search", "near", "within_distance", "show", "inspect"},
        "amenity": {"search", "near", "within_distance", "show", "inspect"},
        "infrastructure": {
            "search",
            "near",
            "within_distance",
            "show",
            "inspect",
        },
    }
    tokens = {
        token
        for token in re.findall(r"[a-z0-9]+", operation)
        if token not in {"and", "data", "then"}
    }
    candidates = {operation, *tokens}
    for token in tokens:
        candidates.update(aliases.get(token, set()))
    candidates.update(aliases.get(operation, set()))
    candidates.update(aliases.get(operation, set()))
    # Basemap manifests expose the canonical render primitive ``show``.  A
    # basemap switch is still a map render, even though the route operation is
    # intentionally more specific than the manifest operation.
    if "basemap" in tokens:
        candidates.add("show")
    return candidates


###############################################################################
class _UngatedRuntime:
    """Runtime view that treats every entry as enabled and accessible."""

    # -------------------------------------------------------------------------
    def __init__(self, runtime_registry: RuntimeEligibility) -> None:
        self.runtime_registry = runtime_registry

    # -------------------------------------------------------------------------
    def is_enabled(self, capability_id: str) -> bool:
        del capability_id
        return True

    # -------------------------------------------------------------------------
    def access_available(self, capability_id: str) -> bool:
        del capability_id
        return True

    # -------------------------------------------------------------------------
    def supports_mode(self, capability_id: str, mode: str) -> bool:
        return self.runtime_registry.supports_mode(capability_id, mode)


###############################################################################
def _has_explicit_execution_contract(capability: dict[str, Any]) -> bool:
    if is_json_object(capability.get("executionContract")):
        return True
    if is_json_object(capability.get("execution_contract")):
        return True
    metadata = json_object(capability.get("metadata"))
    return is_json_object(metadata.get("execution_contract"))


###############################################################################
def coverage_matches(coverage: str, location: ResolvedLocation) -> bool:
    """Reject a known incompatible jurisdiction, but preserve unknown coverage."""

    normalized = re.sub(r"[^a-z0-9]+", " ", coverage.casefold()).strip()
    if not normalized or any(
        marker in normalized
        for marker in (
            "global",
            "world",
            "source defined",
            "jurisdiction defined",
            "facility defined",
            "regional",
            "local jurisdiction",
        )
    ):
        return True
    country = re.sub(
        r"[^a-z0-9]+",
        " ",
        " ".join(
            value for value in (location.country, location.location_class) if value
        ).casefold(),
    ).strip()
    if not country:
        return True
    coverage_tokens = set(normalized.split())
    country_tokens = set(country.split())
    if (
        ("united" in coverage_tokens and "states" in coverage_tokens)
        or "usa" in coverage_tokens
        or "us" in coverage_tokens
    ):
        return (
            {"united", "states"}.issubset(country_tokens)
            or "usa" in country_tokens
            or "us" in country_tokens
        )
    if (
        "europe" in coverage_tokens
        or "eu" in coverage_tokens
        or "eea" in coverage_tokens
    ):
        return any(
            token in country
            for token in (
                "austria",
                "belgium",
                "croatia",
                "denmark",
                "finland",
                "france",
                "germany",
                "greece",
                "ireland",
                "italy",
                "netherlands",
                "norway",
                "poland",
                "portugal",
                "spain",
                "sweden",
                "switzerland",
                "united kingdom",
            )
        )
    return True


###############################################################################
def _avoid_when_conflicts(
    capability: dict[str, Any],
    query_tokens: set[str],
    location: ResolvedLocation | None,
) -> bool:
    """Reject explicit manifest avoid-conditions before relevance ranking."""

    agentic_use = json_object(capability.get("agenticUse"))
    if not agentic_use:
        agentic_use = json_object(capability.get("agentic_use"))
    raw_avoid = agentic_use.get("avoidWhen")
    if not is_json_array(raw_avoid):
        return False

    ignored = {
        "a",
        "an",
        "and",
        "analysis",
        "chat",
        "context",
        "for",
        "general",
        "in",
        "not",
        "of",
        "or",
        "request",
        "requests",
        "source",
        "the",
        "use",
        "with",
    }
    for raw_phrase in raw_avoid:
        phrase = str(raw_phrase or "").casefold()
        phrase_tokens = {
            token for token in re.findall(r"[a-z0-9]+", phrase) if token not in ignored
        }
        if not phrase_tokens:
            continue
        # A missing location is a prerequisite state, not a catalog conflict.
        # The native tool registry withholds discovery/execution until the
        # resolver has produced one.  Filtering here permanently removed
        # otherwise valid candidates before that prerequisite could run.
        if "no geographic context" in phrase and location is None:
            continue
        # The condition is the whole phrase: "satellite infrared imagery" must
        # not veto "rain radar imagery" on the shared word "imagery".
        if phrase_tokens.issubset(query_tokens):
            return True
    return False


###############################################################################
def _declared_domains(capability: dict[str, Any]) -> set[CapabilityDomain]:
    agentic_use = json_object(capability.get("agenticUse"))
    if not agentic_use:
        agentic_use = json_object(capability.get("agentic_use"))
    raw_domains = agentic_use.get("domains")
    declared: set[CapabilityDomain] = set()
    if is_json_array(raw_domains):
        for value in raw_domains:
            try:
                declared.add(CapabilityDomain(str(value)))
            except ValueError:
                continue
    return declared


###############################################################################
def _searchable_text(capability: dict[str, Any]) -> set[str]:
    agentic_use = json_object(capability.get("agenticUse"))
    if not agentic_use:
        agentic_use = json_object(capability.get("agentic_use"))
    metadata = json_object(capability.get("metadata"))
    values: list[object] = [
        capability.get("id"),
        capability.get("name"),
        capability.get("description"),
        capability.get("capabilities"),
        agentic_use.get("plannerHints"),
        agentic_use.get("intentTags"),
        agentic_use.get("requiredUserAction"),
        metadata.get("keywords"),
        metadata.get("action_tags"),
        metadata.get("supported_categories"),
        metadata.get("task_tags"),
        metadata.get("primary_use_cases"),
        metadata.get("search_examples"),
        metadata.get("human_summary"),
        metadata.get("variables"),
        metadata.get("label"),
    ]
    return {
        token
        for value in values
        for token in _query_tokens(value if is_json_array(value) else [value])
    }


###############################################################################
def _subject_terms(capability: dict[str, Any]) -> set[str]:
    """Return the terms of the curated fields that name what a capability provides."""

    agentic_use = json_object(capability.get("agenticUse"))
    metadata = json_object(capability.get("metadata"))
    values: list[object] = [
        capability.get("id"),
        capability.get("name"),
        agentic_use.get("plannerHints"),
        agentic_use.get("intentTags"),
        metadata.get("keywords"),
        metadata.get("action_tags"),
        metadata.get("supported_categories"),
        metadata.get("variables"),
        metadata.get("label"),
    ]
    return _raw_query_tokens(
        [
            item
            for value in values
            for item in (value if is_json_array(value) else [value])
        ]
    )


###############################################################################
def _names_subject(query_terms: set[str], subject_terms: set[str]) -> bool:
    """Return whether a query term equals a subject term or compounds it (wildfire, fire)."""

    return any(
        term == subject
        or (len(subject) >= 4 and (term.startswith(subject) or term.endswith(subject)))
        for term in query_terms
        for subject in subject_terms
    )


###############################################################################
def _variable_terms(capability: dict[str, Any]) -> set[str]:
    """Return the terms of the variables a capability declares it provides."""

    metadata = json_object(capability.get("metadata"))
    variables = metadata.get("variables")
    return _raw_query_tokens(variables if is_json_array(variables) else [variables])


###############################################################################
def _identity_searchable_text(capability: dict[str, Any]) -> set[str]:
    """Return high-signal identity terms used only for deterministic ranking."""

    values: list[object] = [
        capability.get("id"),
        capability.get("name"),
        capability.get("description"),
        capability.get("capabilities"),
    ]
    return {
        token
        for value in values
        for token in _raw_query_tokens(value if is_json_array(value) else [value])
    }


###############################################################################
def _routing_query_terms(values: Sequence[object]) -> tuple[set[str], bool]:
    """Return bounded semantic terms and whether a routing alias was used."""

    terms: set[str] = set()
    recognized = False
    for value in values:
        normalized = re.sub(
            r"\s+",
            " ",
            re.sub(r"[^a-z0-9]+", " ", str(value or "").casefold()),
        ).strip()
        for phrase, aliases in _ROUTING_QUERY_PHRASES:
            if phrase not in normalized:
                continue
            normalized = normalized.replace(phrase, " ")
            terms.update(aliases)
            recognized = True
        for token in _raw_query_tokens([normalized]):
            aliases = _ROUTING_QUERY_ALIASES.get(token)
            if aliases is not None:
                terms.update(aliases)
                recognized = True
            elif token not in _ROUTING_CONTEXT_TOKENS:
                terms.add(token)
    return terms, recognized


###############################################################################
def _routing_variant_matches(
    capability: dict[str, Any],
    values: Sequence[object],
    *,
    include_hints: bool = True,
) -> bool:
    """Match any semantic query variant against one catalog capability."""

    searchable = _routing_searchable_text(capability, include_hints=include_hints)
    for value in values:
        terms, recognized = _routing_query_terms([value])
        if not recognized:
            # A plain subject query ("pharmacies") is a variant as well; it
            # matches when the catalog names that subject.
            if terms.intersection(searchable):
                return True
            continue
        required = terms.intersection(_ROUTING_CANONICAL_TERMS)
        unmapped = terms.difference(_ROUTING_CANONICAL_TERMS)
        if required.issubset(searchable) and (
            not unmapped or unmapped.issubset(searchable)
        ):
            return True
    return False


###############################################################################
def _covers_most_of_query(capability: dict[str, Any], queries: Sequence[str]) -> bool:
    """Match an entry that covers more than half of a query's subject words.

    One extra word must not hide a source, while a single shared word ("house
    prices" and residential buildings) is not enough to offer one.  Half is
    enough when the shared words include the last one, which names the subject
    ("road noise" is noise), and the entry declares it.
    """

    searchable = _routing_searchable_text(capability) | _searchable_text(capability)
    for query in queries:
        words = [
            word
            for word in re.findall(r"[a-z][a-z0-9]+", query.casefold())
            if not _raw_query_tokens([word]).intersection(_ROUTING_CONTEXT_TOKENS)
        ]
        matched = sum(
            bool(
                _raw_query_tokens([word]).intersection(searchable)
                or _routing_query_terms([word])[0].intersection(searchable)
            )
            for word in words
        )
        if matched * 2 > len(words):
            return True
        if (
            words
            and matched * 2 == len(words)
            and _raw_query_tokens([words[-1]]).intersection(_entry_tags(capability))
        ):
            return True
    return False


###############################################################################
def _routing_searchable_text(
    capability: dict[str, Any], *, include_hints: bool = True
) -> set[str]:
    """Return explicit catalog terms plus narrowly derived subject aliases."""

    agentic_use = json_object(capability.get("agenticUse"))
    if not agentic_use:
        agentic_use = json_object(capability.get("agentic_use"))
    metadata = json_object(capability.get("metadata"))
    values: list[object] = [
        capability.get("id"),
        capability.get("name"),
        capability.get("description"),
        capability.get("capabilities"),
        agentic_use.get("intentTags"),
        metadata.get("semantic_aliases"),
        metadata.get("action_tags"),
        metadata.get("supported_categories"),
        metadata.get("variables"),
        metadata.get("label"),
    ]
    if include_hints:
        values.extend(
            [agentic_use.get("plannerHints"), agentic_use.get("requiredUserAction")]
        )
    terms = {
        token
        for value in values
        for token in _raw_query_tokens(value if is_json_array(value) else [value])
    }
    if "worldcover" in terms:
        terms.update({"worldcover", "landcover", "vegetation"})
    if "landcover" in terms or {"land", "cover"}.issubset(terms):
        terms.update({"landcover", "vegetation"})
    if {"air", "quality"}.issubset(terms):
        terms.add("air_quality")
    if terms.intersection({"vegetation", "ndvi"}):
        terms.add("vegetation")
    if terms.intersection({"poi", "amenity", "amenities", "place", "places"}):
        terms.add("poi")
    if "residential" in terms and terms.intersection(
        {"building", "buildings", "footprint", "footprints", "housing"}
    ):
        terms.add("residential_buildings")
    if "census" in terms and terms.intersection(
        {"demographic", "demographics", "population"}
    ):
        terms.add("census_demographics")
    if "ev" in terms and terms.intersection({"charging", "charger"}):
        terms.add("ev_charging")
    if "electric" in terms and terms.intersection({"charging", "charger"}):
        terms.add("ev_charging")
    if "usgs" in terms and terms.intersection({"earthquake", "seismic", "hazard"}):
        terms.add("usgs_hazard")
    return terms


###############################################################################
def _query_tokens(values: Sequence[object]) -> set[str]:
    tokens: set[str] = set()
    for value in values:
        for token in re.findall(r"[a-z0-9]+", str(value or "").casefold()):
            if len(token) <= 1:
                continue
            token = _canonical_modifier(token)
            tokens.add(token)
            if token.endswith("ies") and len(token) > 4:
                tokens.add(token[:-3] + "y")
            elif token.endswith("s") and len(token) > 3:
                tokens.add(token[:-1])
            tokens.update(_QUERY_ALIASES.get(token, set()))
    return tokens


###############################################################################
def _entry_tags(item: dict[str, Any]) -> set[str]:
    return {str(tag).casefold() for tag in json_array(item.get("capabilities")) if tag}


###############################################################################
def _source_words(item: dict[str, Any]) -> set[str]:
    """Words naming an entry's source or product, not its subject.

    "MODIS" and "Terra" in ``MODIS_Terra_CorrectedReflectance_TrueColor``
    name the product; "true", "color" and "imagery" are what it shows.
    """

    subject = {
        word for tag in _entry_tags(item) for word in re.findall(r"[a-z0-9]+", tag)
    }
    words = {
        word
        for name in (item.get("id"), item.get("provider"), item.get("name"))
        for word in re.findall(r"[a-z]+", str(name or "").casefold())
    }
    return {
        word
        for word in words - subject - _GENERIC_QUERY_TOKENS - _SOURCE_NAME_FILLER
        if len(word) >= 3
    }


# Words in catalog ids and names that describe a layer rather than name its
# source ("Corrected Reflectance", "Daily", "Satellite").
_SOURCE_NAME_FILLER = frozenset(
    {
        "corrected",
        "reflectance",
        "truecolor",
        "true",
        "color",
        "colour",
        "daily",
        "satellite",
        "layer",
        "data",
        "map",
        "the",
        "and",
        # Everyday words of catalog ids and names; none tells a user which
        # source answered ("nearby cafes", "public transport", "regional").
        "active",
        "annual",
        "change",
        "combined",
        "get",
        "global",
        "interest",
        "local",
        "location",
        "nearby",
        "open",
        "points",
        "potential",
        "public",
        "regional",
        "total",
        "type",
    }
)


###############################################################################
def _raw_query_tokens(values: Sequence[object]) -> set[str]:
    """Return literal query terms for the meaningful-match floor."""

    tokens: set[str] = set()
    for value in values:
        for token in re.findall(r"[a-z0-9]+", str(value or "").casefold()):
            if len(token) <= 1:
                continue
            token = _canonical_modifier(token)
            tokens.add(token)
            if token.endswith("ies") and len(token) > 4:
                tokens.add(token[:-3] + "y")
            elif token.endswith("s") and len(token) > 3:
                tokens.add(token[:-1])
    return tokens

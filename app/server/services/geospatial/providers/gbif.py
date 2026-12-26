from __future__ import annotations

import math
import re
from typing import Any, cast
from urllib.parse import quote, urlencode

from server.common.typing import is_json_array, is_json_object, json_array, json_object
from server.services.geospatial.providers.base import (
    GeospatialProvider,
    ProviderMalformedPayloadError,
    ProviderRequest,
    ProviderResponse,
    ProviderInvalidQueryError,
)
from server.services.geospatial.providers.http import (
    JsonFetcher,
    call_json_fetcher,
    fetch_json_url,
)


###############################################################################
class GBIFProvider(GeospatialProvider):
    provider_id = "gbif"
    OCCURRENCE_SEARCH_URL = "https://api.gbif.org/v1/occurrence/search"
    SPECIES_MATCH_URL = "https://api.gbif.org/v1/species/match"
    SPECIES_SEARCH_URL = "https://api.gbif.org/v1/species/search"
    BACKBONE_DATASET_KEY = "d7dddbf4-2cf0-4f39-9b2a-bb099caae36c"
    DEFAULT_INTERACTIVE_LIMIT = 300
    MAX_INTERACTIVE_LIMIT = 300

    # -------------------------------------------------------------------------
    def __init__(self, *, fetcher: JsonFetcher | None = None) -> None:
        self.fetcher = fetcher or fetch_json_url

    # -------------------------------------------------------------------------
    async def fetch(self, request: ProviderRequest) -> ProviderResponse:
        if request.bbox is None:
            raise ProviderInvalidQueryError(
                "GBIF occurrence search requires a bounded geographic extent "
                "(bbox or a radius around a place)."
            )
        west, south, east, north = request.bbox
        if east < west:
            raise ProviderInvalidQueryError(
                "GBIF occurrence search does not support antimeridian-crossing extents."
            )
        if north < south:
            raise ProviderInvalidQueryError(
                "The requested extent is reversed: north is below south."
            )

        limit = _bounded_int(
            request.params.get("limit"),
            default=self.DEFAULT_INTERACTIVE_LIMIT,
            maximum=self.MAX_INTERACTIVE_LIMIT,
        )
        params: dict[str, str | int] = {
            "geometry": _bbox_wkt(west=west, south=south, east=east, north=north),
            "hasCoordinate": "true",
            "limit": limit,
        }
        applied_filters: list[str] = []
        taxon: dict[str, object] | None = None
        taxon_term, taxon_filter = _taxon_term(request.params)
        if taxon_term is not None:
            taxon = await self._resolve_taxon(taxon_term)
            params["taxonKey"] = cast(int, taxon["taxonKey"])
            if taxon_filter is not None:
                applied_filters.append(taxon_filter)
        for name in ("year", "basisOfRecord"):
            value, from_filter = _option(request.params, name)
            if value is not None:
                params[name] = value
                if from_filter:
                    applied_filters.append(name)

        source_url = f"{self.OCCURRENCE_SEARCH_URL}?{urlencode(params)}"
        payload = await call_json_fetcher(self.fetcher, source_url)
        features = _normalize_occurrences(payload)
        total_matched = _non_negative_int(json_object(payload).get("count"))
        end_of_records = bool(json_object(payload).get("endOfRecords"))
        sampled = total_matched is not None and total_matched > len(features)
        warnings: list[str] = []
        warnings.append(
            "GBIF occurrence-search results require acknowledgement of contributing "
            "datasets and their licences; no single download DOI applies."
        )
        if sampled:
            warnings.append(
                f"GBIF matched {total_matched} records; this interactive result is "
                f"limited to {limit}, the first in GBIF order and not a representative sample."
            )

        return ProviderResponse(
            capability_id=request.capability_id,
            provider_id=self.provider_id,
            payload={
                "renderingMode": "clustered-points",
                "features": features,
                "totalResults": len(features),
                "totalMatched": total_matched,
                "sampleLimit": limit,
                "sampled": sampled,
                "truncated": sampled,
                "appliedTaxon": taxon,
                "endOfRecords": end_of_records,
                "sourceUrl": source_url,
                "provenance": {
                    "citationRequired": True,
                    "citationGuidanceUrl": "https://www.gbif.org/citation-guidelines",
                    "downloadDoi": None,
                },
                "legend": {
                    "type": "category",
                    "label": "GBIF species occurrences",
                },
                "freshnessLabel": "GBIF indexed occurrence records",
            },
            attribution=["GBIF.org and contributing datasets"],
            warnings=warnings,
            result_status="valid_empty" if not features else "ok",
            result_type="features",
            source_url=source_url,
            coverage={
                "type": "bbox",
                "bbox": [west, south, east, north],
                "truncated": sampled,
            },
            applied_filters=applied_filters,
        )

    # -------------------------------------------------------------------------
    async def _resolve_taxon(self, term: str) -> dict[str, object]:
        """Resolve a taxon key, scientific name or common name to a backbone key."""

        if term.isdigit() and int(term) > 0:
            return {"query": term, "taxonKey": int(term)}
        match = json_object(
            await call_json_fetcher(
                self.fetcher, f"{self.SPECIES_MATCH_URL}?{urlencode({'name': term})}"
            )
        )
        usage_key = _optional_positive_int(match.get("usageKey"))
        if usage_key is not None and match.get("matchType") in {"EXACT", "FUZZY"}:
            return {
                "query": term,
                "taxonKey": usage_key,
                "scientificName": match.get("scientificName"),
                "rank": match.get("rank"),
                "matchType": match.get("matchType"),
            }
        # Not a scientific name: accept only a vernacular name that matches
        # exactly, because the search ranks loose relatives first.
        search = json_object(
            await call_json_fetcher(
                self.fetcher,
                f"{self.SPECIES_SEARCH_URL}?"
                + urlencode(
                    {
                        "q": term,
                        "qField": "VERNACULAR",
                        "datasetKey": self.BACKBONE_DATASET_KEY,
                        "status": "ACCEPTED",
                        "limit": 50,
                    }
                ),
            )
        )
        if not is_json_array(search.get("results")):
            raise ProviderMalformedPayloadError("GBIF payload is missing results.")
        wanted = _name_key(term)
        for raw in json_array(search.get("results")):
            usage = json_object(raw)
            names = [
                _name_key(str(json_object(item).get("vernacularName") or ""))
                for item in json_array(usage.get("vernacularNames"))
            ]
            key = _optional_positive_int(usage.get("nubKey") or usage.get("key"))
            if key is not None and wanted in names:
                return {
                    "query": term,
                    "taxonKey": key,
                    "scientificName": usage.get("scientificName"),
                    "rank": usage.get("rank"),
                    "matchType": "VERNACULAR",
                }
        raise ProviderInvalidQueryError(
            f"GBIF could not match the taxon '{term}'. Give a scientific name "
            "(for example 'Aves' or 'Merops apiaster'), an exact common name, "
            "or a GBIF taxonKey; results are not returned unfiltered."
        )


###############################################################################
def _normalize_occurrences(payload: object) -> list[dict[str, object]]:
    if not is_json_object(payload):
        raise ProviderMalformedPayloadError("GBIF payload must be a JSON object.")
    raw_results = payload.get("results")
    if not is_json_array(raw_results):
        raise ProviderMalformedPayloadError("GBIF payload is missing results.")

    features: list[dict[str, object]] = []
    for raw_result in raw_results:
        occurrence = json_object(raw_result)
        latitude = _finite_float(occurrence.get("decimalLatitude"))
        longitude = _finite_float(occurrence.get("decimalLongitude"))
        if latitude is None or longitude is None:
            continue
        if not (-90.0 <= latitude <= 90.0 and -180.0 <= longitude <= 180.0):
            continue
        gbif_id = str(occurrence.get("key") or occurrence.get("gbifID") or "").strip()
        scientific_name = _optional_text(occurrence.get("scientificName"))
        species = _optional_text(occurrence.get("species"))
        display_name = species or scientific_name or "GBIF occurrence"
        record_url = _gbif_url("occurrence", gbif_id)
        dataset_key = _optional_text(occurrence.get("datasetKey"))
        dataset_url = _gbif_url("dataset", dataset_key)
        features.append(
            {
                "id": gbif_id,
                "name": display_name,
                "category": "species_occurrence",
                "source": "gbif",
                "latitude": latitude,
                "longitude": longitude,
                "timestamp": occurrence.get("eventDate"),
                "url": record_url,
                "occurrenceUrl": record_url,
                "datasetUrl": dataset_url,
                "metadata": {
                    "scientificName": scientific_name,
                    "species": species,
                    "taxonKey": occurrence.get("taxonKey"),
                    "basisOfRecord": occurrence.get("basisOfRecord"),
                    "eventDate": occurrence.get("eventDate"),
                    "datasetKey": dataset_key,
                    "datasetTitle": occurrence.get("datasetTitle"),
                    "occurrenceUrl": record_url,
                    "datasetUrl": dataset_url,
                    "coordinateUncertaintyInMeters": occurrence.get(
                        "coordinateUncertaintyInMeters"
                    ),
                    "occurrenceStatus": occurrence.get("occurrenceStatus"),
                    "issues": occurrence.get("issues") or [],
                    "license": occurrence.get("license"),
                    "publishingOrgKey": occurrence.get("publishingOrgKey"),
                },
            }
        )
    return features


###############################################################################
def _option(params: dict[str, Any], name: str) -> tuple[str | None, bool]:
    """A text option from the arguments or the filters, and whether it came
    from the filters."""

    value = _optional_text(params.get(name))
    if value is not None:
        return value, False
    return _optional_text(json_object(params.get("filters")).get(name)), True


###############################################################################
def _taxon_term(params: dict[str, Any]) -> tuple[str | None, str | None]:
    """The requested taxon (key, scientific or common name) and the filter key
    that carried it, if any."""

    for name in ("taxonKey", "taxon", "species", "scientificName", "commonName"):
        value, from_filter = _option(params, name)
        if value is not None:
            return value, name if from_filter else None
    return None, None


###############################################################################
def _name_key(name: str) -> str:
    return " ".join(re.sub(r"[-_]", " ", name).casefold().split())


###############################################################################
def _bbox_wkt(*, west: float, south: float, east: float, north: float) -> str:
    return (
        "POLYGON(("
        f"{west} {south},{east} {south},{east} {north},{west} {north},{west} {south}"
        "))"
    )


###############################################################################
def _gbif_url(resource: str, identifier: object) -> str | None:
    value = _optional_text(identifier)
    return f"https://www.gbif.org/{resource}/{quote(value, safe='')}" if value else None


###############################################################################
def _finite_float(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        number = float(value)
    except TypeError, ValueError:
        return None
    return number if math.isfinite(number) else None


###############################################################################
def _bounded_int(value: object, *, default: int, maximum: int) -> int:
    parsed = _optional_positive_int(value)
    return min(parsed if parsed is not None else default, maximum)


###############################################################################
def _optional_positive_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = int(str(value).strip())
    except TypeError, ValueError:
        return None
    return parsed if parsed > 0 else None


###############################################################################
def _non_negative_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        parsed = int(str(value).strip())
    except TypeError, ValueError:
        return None
    return parsed if parsed >= 0 else None


###############################################################################
def _optional_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None

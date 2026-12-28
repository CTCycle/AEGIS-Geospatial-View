"""Canonical place titles for names the geocoder does not index."""

from __future__ import annotations

import re
from collections import OrderedDict
from dataclasses import dataclass
from urllib.parse import urlencode

from server.common.logger import logger
from server.common.typing import json_array, json_object
from server.services.geospatial.providers.base import ProviderError
from server.services.geospatial.providers.http import (
    JsonFetcher,
    call_json_fetcher,
    fetch_json_url,
    request_timeout_scope,
)

WIKIPEDIA_API_URL = "https://en.wikipedia.org/w/api.php"
USER_AGENT = "AEGIS-Geospatial-View/1.0 (place name lookup)"
LOOKUP_TIMEOUT_S = 5.0
MAX_CACHED_TITLES = 256


###############################################################################
@dataclass(frozen=True)
class PlaceTitle:
    title: str
    wikidata_id: str
    country_code: str | None = None
    latitude: float | None = None
    longitude: float | None = None


###############################################################################
class PlaceTitleLookup:
    """Follow Wikipedia's redirects from a common name to a place's own title.

    "Schiphol airport" is indexed by the geocoder only as "Amsterdam Airport
    Schiphol". The identifier lets the caller verify the geocoder's answer, so
    the article's own position only steers the search.
    """

    # -------------------------------------------------------------------------
    def __init__(self, *, fetcher: JsonFetcher | None = None) -> None:
        self.fetcher = fetcher or fetch_json_url
        self._cache: OrderedDict[str, PlaceTitle | None] = OrderedDict()

    # -------------------------------------------------------------------------
    async def find(self, name: str) -> PlaceTitle | None:
        key = " ".join(name.split())
        if not key or "|" in key:
            return None
        if key in self._cache:
            self._cache.move_to_end(key)
            return self._cache[key]
        params = {
            "action": "query",
            "titles": key[:1].upper() + key[1:],
            "redirects": "1",
            "prop": "pageprops|coordinates",
            "ppprop": "wikibase_item|disambiguation",
            "coprop": "country",
            "format": "json",
            "formatversion": "2",
        }
        try:
            with request_timeout_scope(LOOKUP_TIMEOUT_S):
                payload = await call_json_fetcher(
                    self.fetcher,
                    f"{WIKIPEDIA_API_URL}?{urlencode(params)}",
                    {"User-Agent": USER_AGENT, "Accept": "application/json"},
                )
        except ProviderError as exc:
            # The lookup only widens the search; without it the geocoder's own
            # answer stands. A failure is not cached.
            logger.warning("Place title lookup failed: %s", exc)
            return None
        found = _place_title(payload)
        self._cache[key] = found
        while len(self._cache) > MAX_CACHED_TITLES:
            self._cache.popitem(last=False)
        return found


###############################################################################
def _place_title(payload: object) -> PlaceTitle | None:
    pages = json_array(json_object(json_object(payload).get("query")).get("pages"))
    page = json_object(pages[0]) if pages else {}
    if not page or page.get("missing"):
        return None
    properties = json_object(page.get("pageprops"))
    identifier = str(properties.get("wikibase_item") or "")
    if "disambiguation" in properties or not re.fullmatch(r"Q\d+", identifier):
        return None
    coordinates = json_array(page.get("coordinates"))
    position = json_object(coordinates[0]) if coordinates else {}
    country = str(position.get("country") or "").strip().lower()
    latitude, longitude = position.get("lat"), position.get("lon")
    located = isinstance(latitude, (int, float)) and isinstance(longitude, (int, float))
    return PlaceTitle(
        # "Orange (river)": the qualifier is not part of the name.
        title=re.sub(r"\s*\([^)]*\)$", "", str(page.get("title") or "")).strip(),
        wikidata_id=identifier,
        country_code=country if re.fullmatch(r"[a-z]{2}", country) else None,
        latitude=float(latitude) if located else None,  # type: ignore[arg-type]
        longitude=float(longitude) if located else None,  # type: ignore[arg-type]
    )

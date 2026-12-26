from __future__ import annotations

from server.services.geospatial.normalizers import float_or_none
from server.common.typing import json_object

import csv
import io
import os
import time
from pathlib import Path
from typing import Any

from server.common.paths import ROOT_DIR
from server.services.catalog.loader import country_iso3, country_name
from server.services.geospatial.providers.base import (
    GeospatialProvider,
    ProviderInvalidQueryError,
    ProviderRequest,
    ProviderResponse,
    ProviderUnavailableError,
)
from server.services.geospatial.providers.http import (
    TextFetcher,
    call_text_fetcher,
    fetch_text_url,
)

MOBILITY_DATABASE_CSV_URL = "https://files.mobilitydatabase.org/feeds_v2.csv"
STALE_CATALOG_DAYS = 14


###############################################################################
class MobilityDatabaseProvider(GeospatialProvider):
    """Search the locally cached Mobility Database feed catalog."""

    provider_id = "mobility_database"

    # -------------------------------------------------------------------------
    def __init__(
        self,
        *,
        catalog_path: str | Path | None = None,
        fetcher: TextFetcher | None = None,
        catalog_url: str = MOBILITY_DATABASE_CSV_URL,
    ) -> None:
        cache_root = Path(
            os.getenv("AEGIS_CACHE_ROOT", str(ROOT_DIR / "runtimes" / "cache"))
        )
        self.catalog_path = Path(
            catalog_path
            or os.getenv(
                "AEGIS_MOBILITY_DATABASE_CATALOG_PATH",
                str(cache_root / "mobility-database" / "feeds_v2.csv"),
            )
        ).expanduser()
        self.fetcher = fetcher or fetch_text_url
        self.catalog_url = catalog_url

    # -------------------------------------------------------------------------
    async def fetch(self, request: ProviderRequest) -> ProviderResponse:
        rows = await self._load_rows(refresh=_is_true(request.params.get("refresh")))
        query = str(request.params.get("query") or "").strip().casefold()
        country = _requested_country(request.params)
        place = str(request.params.get("location") or "").strip()
        if place and country is None and (country := country_iso3(place)) is None:
            query = f"{query} {place.casefold()}".strip()
        limit = _bounded_limit(request.params.get("limit"))
        if request.bbox and request.bbox[1] > request.bbox[3]:
            raise ProviderInvalidQueryError(
                "bbox must be west,south,east,north with south <= north."
            )
        matches = [
            normalized
            for row in rows
            if (normalized := self._normalize_row(row)) is not None
            and self._matches(
                normalized, query=query, country=country, bbox=request.bbox
            )
        ]
        matches.sort(
            key=lambda item: (
                str(item.get("name") or item.get("provider") or "").casefold(),
                str(item.get("id") or ""),
            )
        )
        feeds = matches[:limit]
        truncated = len(matches) > len(feeds)
        warnings: list[str] = []
        if truncated:
            warnings.append(
                f"Showing {len(feeds)} of {len(matches)} matching feeds; narrow the "
                "area or query, or raise limit (max 200)."
            )
        age_days = self._catalog_age_days()
        if age_days is not None and age_days > STALE_CATALOG_DAYS:
            warnings.append(
                f"The cached feed catalog is {age_days:.0f} days old; pass refresh=true to update it."
            )
        coverage: dict[str, Any] = {"truncated": truncated}
        if request.bbox and request.params.get("radius_m") is None:
            coverage |= {"bbox": list(request.bbox), "spatial_scope_satisfied": True}
        return ProviderResponse(
            capability_id=request.capability_id,
            provider_id=self.provider_id,
            result_type="metadata",
            result_status="ok" if feeds else "valid_empty",
            partial=truncated,
            warnings=warnings,
            coverage=coverage,
            payload={
                "renderingMode": "metadata-only",
                "type": "search-index",
                "source": "Mobility Database Catalog",
                "catalogUrl": self.catalog_url,
                "feeds": feeds,
                "feedCount": len(feeds),
                "matchCount": len(matches),
                "catalogRecordCount": len(rows),
            },
            attribution=["Mobility Database Catalog (CC0 metadata)"],
        )

    # -------------------------------------------------------------------------
    async def _load_rows(self, *, refresh: bool) -> list[dict[str, str]]:
        if refresh or not self.catalog_path.is_file():
            try:
                text = await call_text_fetcher(self.fetcher, self.catalog_url, None)
                self.catalog_path.parent.mkdir(parents=True, exist_ok=True)
                self.catalog_path.write_text(text, encoding="utf-8")
            except Exception as exc:
                if not self.catalog_path.is_file():
                    raise ProviderUnavailableError(
                        "Mobility Database catalog is unavailable and could not be downloaded."
                    ) from exc
        try:
            return list(
                csv.DictReader(
                    io.StringIO(self.catalog_path.read_text(encoding="utf-8-sig"))
                )
            )
        except (OSError, UnicodeError, csv.Error) as exc:
            raise ProviderUnavailableError(
                "Mobility Database catalog is malformed."
            ) from exc

    # -------------------------------------------------------------------------
    def _catalog_age_days(self) -> float | None:
        try:
            return (time.time() - self.catalog_path.stat().st_mtime) / 86400
        except OSError:
            return None

    # -------------------------------------------------------------------------
    def _normalize_row(self, row: dict[str, str]) -> dict[str, Any] | None:
        source_id = _first(row, "mdb_source_id", "id", "source_id")
        provider = _first(row, "provider", "provider_name")
        if not source_id and not provider:
            return None
        bbox = {
            "minimumLatitude": float_or_none(
                _first(
                    row, "location.bounding_box.minimum_latitude", "minimum_latitude"
                )
            ),
            "maximumLatitude": float_or_none(
                _first(
                    row, "location.bounding_box.maximum_latitude", "maximum_latitude"
                )
            ),
            "minimumLongitude": float_or_none(
                _first(
                    row, "location.bounding_box.minimum_longitude", "minimum_longitude"
                )
            ),
            "maximumLongitude": float_or_none(
                _first(
                    row, "location.bounding_box.maximum_longitude", "maximum_longitude"
                )
            ),
        }
        data_type = _first(row, "data_type")
        direct_download = _first(row, "urls.direct_download", "direct_download_url")
        authentication_type = (
            _first(row, "urls.authentication_type", "authentication_type") or "0"
        )
        return {
            "id": source_id,
            "name": _first(row, "name", "feed_name") or provider,
            "provider": provider,
            "countryCode": (
                country_code := _first(row, "location.country_code", "country_code")
            ),
            "country": country_name(country_code) if country_code else None,
            "subdivisionName": _first(
                row, "location.subdivision_name", "subdivision_name"
            ),
            "municipality": _first(row, "location.municipality", "municipality"),
            "dataType": data_type,
            "status": _first(row, "status") or "active",
            "isOfficial": _bool(_first(row, "is_official")),
            # A realtime row's download URL is the realtime feed, not a schedule.
            "staticFeedUrl": _first(row, "urls.latest", "latest", "latest.url")
            or (direct_download if data_type == "gtfs" else None),
            "license": _first(row, "urls.license", "license", "license_url"),
            "authentication": {
                "type": authentication_type,
                "required": authentication_type not in {"", "0", "none", "None"},
                "infoUrl": _first(
                    row, "urls.authentication_info", "urls.authentication_info_url"
                ),
                "apiKeyParameterName": _first(
                    row, "urls.api_key_parameter_name", "api_key_parameter_name"
                ),
            },
            "realtimeUrl": direct_download if data_type == "gtfs_rt" else None,
            "bbox": bbox,
        }

    # -------------------------------------------------------------------------
    @staticmethod
    def _matches(
        item: dict[str, Any],
        *,
        query: str,
        country: str | None,
        bbox: tuple[float, float, float, float] | None,
    ) -> bool:
        if country and country_iso3(str(item.get("countryCode") or "")) != country:
            return False
        if query:
            haystack = " ".join(
                str(item.get(key) or "")
                for key in (
                    "id",
                    "name",
                    "provider",
                    "dataType",
                    "countryCode",
                    "country",
                    "subdivisionName",
                    "municipality",
                )
            ).casefold()
            if not all(term in haystack for term in query.split()):
                return False
        if bbox:
            item_bbox = json_object(item.get("bbox"))
            west, south, east, north = bbox
            min_lon = item_bbox.get("minimumLongitude")
            max_lon = item_bbox.get("maximumLongitude")
            min_lat = item_bbox.get("minimumLatitude")
            max_lat = item_bbox.get("maximumLatitude")
            if any(value is None for value in (min_lon, max_lon, min_lat, max_lat)):
                return False
            if (
                float(str(max_lon)) < west
                or float(str(min_lon)) > east
                or float(str(max_lat)) < south
                or float(str(min_lat)) > north
            ):
                return False
        return True


###############################################################################
def _requested_country(params: dict[str, Any]) -> str | None:
    """The ISO alpha-3 code of a country the request names, if any."""

    filters = json_object(params.get("filters"))
    value = str(params.get("country") or filters.get("country") or "").strip()
    if not value:
        return None
    code = country_iso3(value)
    if code is None:
        raise ProviderInvalidQueryError(f"'{value}' is not a known country.")
    return code


###############################################################################
def _first(row: dict[str, str], *names: str) -> str | None:
    for name in names:
        value = row.get(name)
        if value is not None and str(value).strip():
            return str(value).strip()
    return None


###############################################################################
def _bool(value: str | None) -> bool | None:
    if value is None or not value.strip():
        return None
    return value.strip().casefold() in {"true", "1", "yes"}


###############################################################################
def _bounded_limit(value: object) -> int:
    try:
        return max(1, min(200, int(str(value or 50))))
    except TypeError, ValueError:
        return 50


###############################################################################
def _is_true(value: object) -> bool:
    return str(value or "").strip().casefold() in {"1", "true", "yes", "refresh"}

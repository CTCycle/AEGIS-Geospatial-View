from __future__ import annotations

import asyncio
import csv
import inspect
import io
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

from server.services.geospatial.normalizers import float_or_none
from server.services.geospatial.providers.base import (
    GeospatialProvider,
    ProviderAuthError,
    ProviderMalformedPayloadError,
    ProviderRequest,
    ProviderResponse,
    ProviderUnavailableError,
)
from server.services.geospatial.providers.http import fetch_text_url
from server.services.geospatial.spatial_constraints import geodesic_distance_m

TextFetcher = Callable[[str], Awaitable[str] | str]

FIRMS_API = "https://firms.modaps.eosdis.nasa.gov/api"
CURRENT_WINDOW = timedelta(hours=24)
# The map draws at most this many points of one layer.
MAX_FEATURES = 5000
_VIIRS_NRT_FEED = re.compile(r"VIIRS_\w+_NRT")


###############################################################################
class NASAFIRMSProvider(GeospatialProvider):
    provider_id = "nasa_firms"

    # -------------------------------------------------------------------------
    def __init__(
        self, *, api_key: str | None = None, fetcher: TextFetcher | None = None
    ) -> None:
        self.api_key = api_key
        self.fetcher = fetcher or _fetch_text_url

    # -------------------------------------------------------------------------
    async def fetch(self, request: ProviderRequest) -> ProviderResponse:
        api_key = (self.api_key or "").strip()
        if not api_key:
            raise ProviderAuthError(
                "NASA_API_KEY is required for NASA FIRMS active fire access."
            )
        if request.params.get("live"):
            return await self._current_fires(request, api_key)
        return ProviderResponse(
            capability_id=request.capability_id,
            provider_id=self.provider_id,
            payload={
                "renderingMode": "clustered-points",
                "status": "server-side-only",
                "message": "NASA FIRMS credentials are retained and used only by the server.",
                "legend": {"type": "active-fire", "label": "Active fire detection"},
                "freshnessLabel": "NASA FIRMS near-real-time detections",
            },
            attribution=["NASA FIRMS"],
            result_type="metadata",
        )

    # -------------------------------------------------------------------------
    async def _current_fires(
        self, request: ProviderRequest, api_key: str
    ) -> ProviderResponse:
        west, south, east, north = request.bbox or (-180.0, -90.0, 180.0, 90.0)
        since = datetime.now(UTC) - CURRENT_WINDOW
        feeds = await self._publishing_feeds(api_key, since.date())
        # A day range counts calendar days and today has barely begun early in
        # the UTC day, so two days are read and cut to the last 24 hours.
        texts = await asyncio.gather(
            *(
                _call_text_fetcher(
                    self.fetcher,
                    f"{FIRMS_API}/area/csv/{api_key}/{feed}/"
                    f"{west},{south},{east},{north}/2",
                )
                for feed in feeds
            )
        )
        features = [
            feature
            for text in texts
            for feature in _normalize_firms_csv(text)
            if _detected_since(feature, since)
        ]
        features = _filter_features_to_radius(features, request.params)
        total = len(features)
        truncated = total > MAX_FEATURES
        if truncated:
            features.sort(key=lambda item: -(item["metadata"]["frp"] or 0.0))
            features = features[:MAX_FEATURES]
        return ProviderResponse(
            capability_id=request.capability_id,
            provider_id=self.provider_id,
            payload={
                "renderingMode": "clustered-points",
                "features": features,
                "totalResults": total,
                "returnedResults": len(features),
                "truncated": truncated,
                "timeMode": "current",
                "legend": {"type": "active-fire", "label": "Active fire detection"},
                "freshnessLabel": "NASA FIRMS near-real-time detections, last 24 hours",
            },
            attribution=["NASA FIRMS"],
            warnings=[
                f"{total} detections matched; the {MAX_FEATURES} with the highest "
                "fire radiative power are returned."
            ]
            if truncated
            else [],
            result_status=(
                "partial" if truncated else "ok" if features else "valid_empty"
            ),
            partial=truncated,
            result_type="features",
            coverage={
                "type": "bbox" if request.bbox else "global",
                "feeds": feeds,
                "truncated": truncated,
                "completeness_note": (
                    "Each point is one satellite's thermal detection in the last 24 "
                    "hours; a fire seen by several satellites or passes appears "
                    "more than once."
                ),
            },
        )

    # -------------------------------------------------------------------------
    async def _publishing_feeds(self, api_key: str, day: date) -> list[str]:
        """The near-real-time VIIRS feeds with data on or after ``day``.

        Satellites stop reporting without their feed disappearing: it goes on
        answering with no rows, which must not be read as "no fires".
        """

        text = await _call_text_fetcher(
            self.fetcher, f"{FIRMS_API}/data_availability/csv/{api_key}/ALL"
        )
        feeds = [
            row["data_id"]
            for row in _read_csv(text, {"data_id", "max_date"})
            if _VIIRS_NRT_FEED.fullmatch(row["data_id"] or "")
            and (row["max_date"] or "") >= day.isoformat()
        ]
        if not feeds:
            raise ProviderUnavailableError(
                "No NASA FIRMS VIIRS satellite is publishing current detections."
            )
        return feeds


###############################################################################
async def _call_text_fetcher(fetcher: TextFetcher, url: str) -> str:
    value = fetcher(url)
    if inspect.isawaitable(value):
        return await value
    return value


###############################################################################
async def _fetch_text_url(url: str) -> str:
    return await fetch_text_url(url)


###############################################################################
def _read_csv(text: str, required: set[str]) -> list[dict[str, str]]:
    """Rows of a FIRMS table; an error page or empty body is not an empty table."""

    try:
        reader = csv.DictReader(io.StringIO(text))
        if not required.issubset(reader.fieldnames or []):
            raise ProviderMalformedPayloadError(
                "NASA FIRMS did not return the expected CSV table."
            )
        return list(reader)
    except csv.Error as exc:
        raise ProviderMalformedPayloadError(
            "NASA FIRMS returned malformed CSV."
        ) from exc


###############################################################################
def _detected_since(feature: dict[str, Any], since: datetime) -> bool:
    timestamp = feature["timestamp"]
    return timestamp is not None and datetime.fromisoformat(timestamp) >= since


###############################################################################
def _normalize_firms_csv(csv_text: str) -> list[dict[str, Any]]:
    rows = _read_csv(csv_text, {"latitude", "longitude", "acq_date", "acq_time"})
    features: list[dict[str, Any]] = []
    for row in rows:
        latitude = float_or_none(row.get("latitude"))
        longitude = float_or_none(row.get("longitude"))
        if latitude is None or longitude is None:
            continue
        features.append(
            {
                "id": row.get("fire_id")
                or f"firms:{latitude:.5f}:{longitude:.5f}:{row.get('acq_date', '')}:{row.get('acq_time', '')}",
                "name": "Active fire detection",
                "category": "active_fire",
                "latitude": latitude,
                "longitude": longitude,
                "brightness": float_or_none(
                    row.get("bright_ti4") or row.get("brightness")
                ),
                "confidence": row.get("confidence"),
                "timestamp": _firms_timestamp(row),
                "metadata": {
                    "satellite": row.get("satellite"),
                    "instrument": row.get("instrument"),
                    "frp": float_or_none(row.get("frp")),
                    "daynight": row.get("daynight"),
                },
            }
        )
    return features


###############################################################################
def _firms_timestamp(row: dict[str, str]) -> str | None:
    day = (row.get("acq_date") or "").strip()
    time = (row.get("acq_time") or "").strip().zfill(4)
    timestamp = f"{day}T{time[:2]}:{time[2:]}:00Z"
    try:
        datetime.fromisoformat(timestamp)
    except ValueError:
        return None
    return timestamp


###############################################################################
def _filter_features_to_radius(
    features: list[dict[str, Any]],
    params: dict[str, Any],
) -> list[dict[str, Any]]:
    latitude = float_or_none(str(params.get("latitude")))
    longitude = float_or_none(str(params.get("longitude")))
    radius_m = float_or_none(str(params.get("radius_m")))
    if latitude is None or longitude is None or radius_m is None or radius_m <= 0:
        return features
    return [
        feature
        for feature in features
        if geodesic_distance_m(
            latitude,
            longitude,
            float(feature["latitude"]),
            float(feature["longitude"]),
        )
        <= radius_m
    ]

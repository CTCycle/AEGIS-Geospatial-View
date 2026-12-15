"""GDACS disaster alerts: event points with alert level and severity.

GDACS reports one representative point per event episode. The point is a
reported event location, not an affected area: features carry
``footprint_basis: reported_point`` so derived analysis never treats it as an
inundation or impact footprint.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode

from server.common.typing import is_json_array, is_json_object, json_object
from server.services.geospatial.providers.base import (
    ProviderError,
    ProviderInvalidQueryError,
    ProviderMalformedPayloadError,
    ProviderRequest,
    ProviderResponse,
    ProviderTimeoutError,
)
from server.services.geospatial.providers.usgs import request_scope_bbox
from server.services.geospatial.providers.http import (
    JsonFetcher,
    call_json_fetcher,
    fetch_feature_json_url,
)

GDACS_EVENTS_URL = "https://www.gdacs.org/gdacsapi/api/events/geteventlist/SEARCH"
GDACS_ATTRIBUTION = "GDACS, Global Disaster Alert and Coordination System (UN, EC)"
GDACS_RANGE_MAX_DAYS = 366
GDACS_CURRENT_DAYS = 7
# The event list returns pages of 100; a bounded number of pages is read.
GDACS_PAGE_SIZE = 100
GDACS_MAX_PAGES = 10
# GDACS answers a page in 1-4 s and cannot filter by area, so pages are read in
# parallel waves under a time budget that stays inside the provider deadline.
GDACS_PAGE_CONCURRENCY = 5
GDACS_TIME_BUDGET_SECONDS = 20.0
EVENT_TYPES: dict[str, str] = {
    "earthquake": "EQ",
    "earthquakes": "EQ",
    "eq": "EQ",
    "cyclone": "TC",
    "cyclones": "TC",
    "tropical cyclone": "TC",
    "hurricane": "TC",
    "typhoon": "TC",
    "tc": "TC",
    "flood": "FL",
    "floods": "FL",
    "fl": "FL",
    "volcano": "VO",
    "volcanoes": "VO",
    "volcanic eruption": "VO",
    "vo": "VO",
    "drought": "DR",
    "droughts": "DR",
    "dr": "DR",
    "wildfire": "WF",
    "wildfires": "WF",
    "forest fire": "WF",
    "wf": "WF",
}
ALERT_LEVELS = {"green": "Green", "orange": "Orange", "red": "Red"}


###############################################################################
class GDACSProvider:
    provider_id = "gdacs"

    # -------------------------------------------------------------------------
    def __init__(self, *, fetcher: JsonFetcher | None = None) -> None:
        self.fetcher: JsonFetcher = fetcher or fetch_feature_json_url

    # -------------------------------------------------------------------------
    async def fetch(self, request: ProviderRequest) -> ProviderResponse:
        start, end = _time_range(request)
        event_types, alert_levels = _categories(request.params.get("categories"))
        query: dict[str, str] = {
            "eventlist": ";".join(event_types or sorted(set(EVENT_TYPES.values()))),
            "fromDate": start.date().isoformat(),
            "toDate": end.date().isoformat(),
            # Without alertlevel the API silently omits Green alerts.
            "alertlevel": ";".join(alert_levels or list(ALERT_LEVELS.values())),
        }
        url = f"{GDACS_EVENTS_URL}?{urlencode(query)}"
        events, truncated, page_warnings = await self._read_pages(url)
        features = _within_bbox(_unique(events), request_scope_bbox(request))
        times = [
            value
            for value in (item.get("time") for item in features)
            if isinstance(value, int)
        ]
        return ProviderResponse(
            capability_id=request.capability_id,
            provider_id=self.provider_id,
            payload={
                "renderingMode": "clustered-points",
                "legend": {"type": "category", "label": "GDACS alert level"},
                "freshnessLabel": f"GDACS events {start.date()} to {end.date()}",
                "features": features,
                "totalResults": len(features),
            },
            attribution=[GDACS_ATTRIBUTION],
            warnings=page_warnings,
            result_status=(
                "partial"
                if truncated and features
                else "ok"
                if features
                else "valid_empty"
            ),
            partial=truncated and bool(features),
            result_type="features",
            observation_time=datetime.fromtimestamp(max(times) / 1000, UTC).isoformat()
            if times
            else None,
            coverage={
                "type": "bbox" if request_scope_bbox(request) else "global",
                "temporal_scope_satisfied": True,
                "truncated": truncated,
                "footprint_basis": "reported_point",
                "completeness_note": (
                    "GDACS lists events that crossed its alert models; each point is a "
                    "reported event location, not an affected-area footprint."
                ),
            },
            source_url=url,
        )

    # -------------------------------------------------------------------------
    async def _read_pages(
        self, url: str
    ) -> tuple[list[dict[str, object]], bool, list[str]]:
        """Read event pages in parallel waves; a short or failed read is disclosed."""

        events: list[dict[str, object]] = []
        deadline = asyncio.get_running_loop().time() + GDACS_TIME_BUDGET_SECONDS
        page = 1
        while page <= GDACS_MAX_PAGES:
            wave = range(page, min(page + GDACS_PAGE_CONCURRENCY, GDACS_MAX_PAGES + 1))
            remaining = deadline - asyncio.get_running_loop().time()
            tasks = [
                asyncio.create_task(
                    call_json_fetcher(
                        self.fetcher, f"{url}&{urlencode({'pagenumber': number})}"
                    )
                )
                for number in wave
            ]
            _, pending = await asyncio.wait(tasks, timeout=max(remaining, 0.0))
            for task in pending:
                task.cancel()
            batches: list[list[dict[str, object]] | None] = []
            for task in tasks:
                if task in pending:
                    batches.append(None)
                    continue
                try:
                    batches.append(normalize_gdacs_events(task.result()))
                except ProviderError:
                    if page == 1 and task is tasks[0]:
                        raise
                    batches.append(None)
            for batch in batches:
                if batch is None:
                    if pending and not events:
                        raise ProviderTimeoutError(
                            "GDACS did not answer within the time budget."
                        )
                    reason = (
                        "The time budget ran out"
                        if pending
                        else "A GDACS page could not be read"
                    )
                    return events, True, [_page_warning(reason)]
                events.extend(batch)
                if len(batch) < GDACS_PAGE_SIZE:
                    return events, False, []
            page += GDACS_PAGE_CONCURRENCY
        return (
            events,
            True,
            [
                _page_warning(
                    f"Result capped at {GDACS_MAX_PAGES * GDACS_PAGE_SIZE} events"
                )
            ],
        )


###############################################################################
def _page_warning(reason: str) -> str:
    return (
        f"{reason}; the list is incomplete, so narrow the period, event types or "
        "alert levels for the rest."
    )


###############################################################################
def normalize_gdacs_events(payload: object) -> list[dict[str, object]]:
    if not is_json_object(payload) or not is_json_array(payload.get("features")):
        raise ProviderMalformedPayloadError(
            "GDACS payload must be a GeoJSON FeatureCollection."
        )
    features: list[dict[str, object]] = []
    for item in json_object(payload).get("features", []):
        feature = json_object(item)
        coordinates = json_object(feature.get("geometry")).get("coordinates")
        if not is_json_array(coordinates) or len(coordinates) < 2:
            continue
        longitude, latitude = coordinates[0], coordinates[1]
        if not (
            isinstance(latitude, int | float)
            and isinstance(longitude, int | float)
            and -90.0 <= latitude <= 90.0
            and -180.0 <= longitude <= 180.0
        ):
            continue
        properties = json_object(feature.get("properties"))
        severity = json_object(properties.get("severitydata"))
        links = json_object(properties.get("url"))
        event_type = str(properties.get("eventtype") or "")
        event_id = properties.get("eventid")
        features.append(
            {
                "id": f"{event_type}{event_id}-{properties.get('episodeid')}",
                "name": properties.get("name") or properties.get("eventname"),
                "category": event_type,
                "latitude": float(latitude),
                "longitude": float(longitude),
                "alert_level": properties.get("alertlevel"),
                "alert_score": properties.get("alertscore"),
                "severity": severity.get("severity"),
                "severity_text": severity.get("severitytext"),
                "severity_unit": severity.get("severityunit"),
                "country": properties.get("country"),
                "time": _epoch_ms(properties.get("fromdate")),
                "end_time": _epoch_ms(properties.get("todate")),
                "is_current": properties.get("iscurrent"),
                "footprint_basis": "reported_point",
                "url": links.get("report"),
            }
        )
    return features


###############################################################################
def _time_range(request: ProviderRequest) -> tuple[datetime, datetime]:
    end_value = request.params.get("end_time_iso")
    try:
        end = (
            datetime.fromisoformat(str(end_value).replace("Z", "+00:00"))
            if end_value
            else datetime.now(UTC)
        )
    except ValueError as exc:
        raise ProviderInvalidQueryError("The end time must be ISO-8601.") from exc
    end = end if end.tzinfo else end.replace(tzinfo=UTC)
    start = request.time or end - timedelta(days=GDACS_CURRENT_DAYS)
    start = start if start.tzinfo else start.replace(tzinfo=UTC)
    if end <= start:
        raise ProviderInvalidQueryError("The end time must follow the start time.")
    if end - start > timedelta(days=GDACS_RANGE_MAX_DAYS):
        raise ProviderInvalidQueryError(
            f"GDACS ranges are limited to {GDACS_RANGE_MAX_DAYS} days."
        )
    return start, end


###############################################################################
def _categories(value: object) -> tuple[list[str], list[str]]:
    """Split category arguments into GDACS event-type and alert-level codes."""

    event_types: list[str] = []
    alert_levels: list[str] = []
    for raw in value if is_json_array(value) else []:
        term = str(raw).strip().casefold()
        if term in EVENT_TYPES and EVENT_TYPES[term] not in event_types:
            event_types.append(EVENT_TYPES[term])
        elif term.removesuffix(" alert") in ALERT_LEVELS:
            alert_levels.append(ALERT_LEVELS[term.removesuffix(" alert")])
        else:
            raise ProviderInvalidQueryError(
                f"Unknown GDACS category '{raw}'. Use event types (earthquake, cyclone, "
                "flood, volcano, drought, wildfire) or alert levels (green, orange, red)."
            )
    return event_types, alert_levels


###############################################################################
def _within_bbox(
    features: list[dict[str, object]], bbox: tuple[float, float, float, float] | None
) -> list[dict[str, object]]:
    if bbox is None:
        return features
    west, south, east, north = bbox
    kept: list[dict[str, object]] = []
    for item in features:
        lon, lat = item["longitude"], item["latitude"]
        assert isinstance(lon, float) and isinstance(lat, float)
        inside_lon = west <= lon <= east if west <= east else lon >= west or lon <= east
        if inside_lon and south <= lat <= north:
            kept.append(item)
    return kept


###############################################################################
def _unique(features: list[dict[str, object]]) -> list[dict[str, object]]:
    """Drop events repeated across pages (the list can shift while paging)."""

    seen: set[object] = set()
    unique: list[dict[str, object]] = []
    for item in features:
        if item["id"] not in seen:
            seen.add(item["id"])
            unique.append(item)
    return unique


###############################################################################
def _epoch_ms(value: object) -> int | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return int(
        (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).timestamp() * 1000
    )

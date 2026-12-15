from __future__ import annotations

from server.common.typing import is_json_array, is_json_object, json_array, json_object

import asyncio
import logging
import math
import re
import threading
import time
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any, cast
from urllib.parse import urlencode

import httpx

from server.configurations.settings import OpenMeteoSettings
from server.common.time import parse_retry_after
from server.services.geospatial.providers.http import async_http_client

WEATHER_GRID_BATCH_SIZE = 100
WEATHER_GRID_BATCH_ATTEMPTS = 2
WEATHER_GRID_BATCH_RETRY_DELAY_S = 1.0
# Grid batches in flight per call. Every request still reserves its own rate
# slot, so this bounds overlap rather than the provider request rate.
WEATHER_GRID_MAX_CONCURRENT_BATCHES = 3
OPENMETEO_ELEVATION_BASE_URL = "https://api.open-meteo.com/v1/elevation"
OPENMETEO_CACHE_MAX_ENTRIES = 512
# Dated windows the forecast endpoints accept: days before today and days
# from today inclusive (the ``past_days`` / ``forecast_days`` maxima).
OPENMETEO_MAX_PAST_DAYS = 92
OPENMETEO_WEATHER_MAX_FORECAST_DAYS = 16
OPENMETEO_AIR_QUALITY_MAX_FORECAST_DAYS = 7

LOGGER = logging.getLogger(__name__)


###############################################################################
def zoned_observation_time(stamp: object, payload: dict[str, Any]) -> object:
    """Attach the point's UTC offset to a local Open-Meteo timestamp.

    With ``timezone=auto`` Open-Meteo reports local wall-clock times without an
    offset, which downstream scope checks would read as UTC.
    """

    offset = payload.get("utc_offset_seconds")
    if (
        not isinstance(stamp, str)
        or not isinstance(offset, (int, float))
        or isinstance(offset, bool)
    ):
        return stamp
    try:
        parsed = datetime.fromisoformat(stamp)
    except ValueError:
        return stamp
    if parsed.tzinfo is not None:
        return stamp
    return parsed.replace(tzinfo=timezone(timedelta(seconds=offset))).isoformat()


###############################################################################
class OpenMeteoServiceError(Exception):
    """Base exception for Open-Meteo failures."""


###############################################################################
class OpenMeteoRequestError(OpenMeteoServiceError):
    """Raised when Open-Meteo cannot fulfill a request."""

    # -------------------------------------------------------------------------
    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


###############################################################################
class OpenMeteoRateLimitError(OpenMeteoRequestError):
    """Raised when Open-Meteo answers HTTP 429."""

    # -------------------------------------------------------------------------
    def __init__(
        self, message: str, *, retry_after_seconds: float | None = None
    ) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


###############################################################################
def clip_window_to_forecast_range(
    window: tuple[datetime, datetime], now: datetime, *, max_forecast_days: int
) -> tuple[datetime, datetime] | None:
    """Clip a UTC window to the dates the forecast endpoint can serve.

    Returns None when no part of the window is servable.
    """

    today = now.astimezone(UTC).date()
    earliest = datetime.combine(
        today - timedelta(days=OPENMETEO_MAX_PAST_DAYS), datetime.min.time(), UTC
    )
    # ``max_forecast_days`` counts today, so the last servable date is one
    # day earlier and the window ends with that date's last hour.
    latest = datetime.combine(
        today + timedelta(days=max_forecast_days - 1), datetime.min.time(), UTC
    ) + timedelta(hours=23)
    start, end = max(window[0], earliest), min(window[1], latest)
    return (start, end) if end > start else None


###############################################################################
def window_query_params(window: tuple[datetime, datetime]) -> dict[str, str]:
    """Exact-date request parameters for a UTC window.

    Hours are hour-ending, so the first covered stamp is one hour after the
    window start and the last is the window end. UTC keeps the returned
    stamps on the requested instants.
    """

    start_date: date = window[0].astimezone(UTC).date()
    end_date: date = window[1].astimezone(UTC).date()
    return {
        "start_date": start_date.isoformat(),
        "end_date": end_date.isoformat(),
        "timezone": "UTC",
    }


###############################################################################
def requested_hourly_variables(attributes: object) -> tuple[str, ...]:
    """Hourly weather variables named by requested attributes.

    Names are compared without case or separators ("cloud cover" is
    ``cloud_cover``); the grid always carries temperature and precipitation.
    Attributes the service does not offer are left to the caller to report.
    """

    if not isinstance(attributes, list):
        return ()
    wanted = {
        re.sub(r"[^a-z0-9]+", "", str(item).casefold())
        for item in cast(list[object], attributes)
    }
    return tuple(
        name
        for name in OpenMeteoService.WEATHER_VARIABLES
        if name.replace("_", "") in wanted
        and name not in OpenMeteoService.WEATHER_GRID_VARIABLES
    )


###############################################################################
class OpenMeteoService:
    WEATHER_VARIABLES = (
        "temperature_2m",
        "precipitation",
        "weather_code",
        "relative_humidity_2m",
        "surface_pressure",
        "wind_speed_10m",
        "wind_direction_10m",
        "wind_gusts_10m",
        "precipitation_probability",
        "cloud_cover",
    )
    WEATHER_GRID_VARIABLES = ("temperature_2m", "precipitation")
    WEATHER_CURRENT_VARIABLES = (
        "temperature_2m",
        "precipitation",
        "weather_code",
        "relative_humidity_2m",
        "surface_pressure",
        "wind_speed_10m",
        "wind_direction_10m",
        "wind_gusts_10m",
    )
    AIR_QUALITY_VARIABLES = (
        "pm10",
        "pm2_5",
        "carbon_monoxide",
        "nitrogen_dioxide",
        "ozone",
        "sulphur_dioxide",
    )

    # -------------------------------------------------------------------------
    def __init__(
        self,
        *,
        settings: OpenMeteoSettings | None = None,
        weather_base_url: str | None = None,
        air_quality_base_url: str | None = None,
        elevation_base_url: str | None = None,
        user_agent: str | None = None,
        timeout_s: float | None = None,
        cache_ttl_s: float | None = None,
        min_call_interval_s: float | None = None,
        grid_batch_concurrency: int = WEATHER_GRID_MAX_CONCURRENT_BATCHES,
    ) -> None:
        configured = settings or OpenMeteoSettings()
        self.weather_base_url = weather_base_url or configured.weather_base_url
        self.air_quality_base_url = (
            air_quality_base_url or configured.air_quality_base_url
        )
        self.elevation_base_url = elevation_base_url or OPENMETEO_ELEVATION_BASE_URL
        self.user_agent = user_agent or configured.user_agent
        self.timeout_s = timeout_s if timeout_s is not None else configured.timeout
        self.cache_ttl_s = max(
            cache_ttl_s if cache_ttl_s is not None else configured.cache_ttl_s,
            30.0,
        )
        self.min_call_interval_s = max(
            min_call_interval_s
            if min_call_interval_s is not None
            else configured.min_call_interval_s,
            0.05,
        )
        self.grid_batch_concurrency = max(1, grid_batch_concurrency)
        self._lock = threading.Lock()
        self._last_call_by_key: dict[str, float] = {}
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}

    # -------------------------------------------------------------------------
    async def get_weather_grid(
        self,
        points: list[tuple[float, float]],
        past_days: int,
        *,
        forecast_days: int = 1,
        window: tuple[datetime, datetime] | None = None,
        extra_variables: tuple[str, ...] = (),
        failure_reasons: list[str] | None = None,
    ) -> list[dict[str, Any] | None]:
        """Fetch a grid in cached multi-location calls of at most 100 points.

        The result is aligned with ``points``: entry ``i`` is the sample for
        ``points[i]`` or ``None`` when it is missing. A failed batch leaves its
        points missing; the call raises only when every batch failed or the
        provider rate-limited the grid, which also cancels pending batches.
        """
        if not points:
            raise ValueError("Weather grids require at least one point.")
        batches = [
            points[start : start + WEATHER_GRID_BATCH_SIZE]
            for start in range(0, len(points), WEATHER_GRID_BATCH_SIZE)
        ]
        semaphore = asyncio.Semaphore(self.grid_batch_concurrency)

        async def fetch(
            batch: list[tuple[float, float]],
        ) -> tuple[list[dict[str, Any] | None], OpenMeteoServiceError | None]:
            async with semaphore:
                for attempt in range(WEATHER_GRID_BATCH_ATTEMPTS):
                    try:
                        return await self._weather_grid_batch(
                            batch, past_days, forecast_days, window, extra_variables
                        ), None
                    except OpenMeteoRateLimitError:
                        raise
                    except OpenMeteoServiceError as exc:
                        LOGGER.warning(
                            "openmeteo grid batch failed points=%d attempt=%d error=%s",
                            len(batch),
                            attempt + 1,
                            exc,
                        )
                        status = getattr(exc, "status_code", None)
                        transient = status is None or status >= 500
                        if attempt + 1 < WEATHER_GRID_BATCH_ATTEMPTS and transient:
                            await asyncio.sleep(WEATHER_GRID_BATCH_RETRY_DELAY_S)
                            continue
                        if failure_reasons is not None:
                            failure_reasons.append(str(exc))
                        return [None] * len(batch), exc
                raise AssertionError("unreachable")

        tasks = [asyncio.create_task(fetch(batch)) for batch in batches]
        try:
            outcomes = await asyncio.gather(*tasks)
        finally:
            # A batch still waiting for its rate slot never sends and one
            # already in flight is cancelled with its request. No task
            # outlives this call.
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        failures = [error for _, error in outcomes if error is not None]
        if len(failures) == len(batches):
            raise failures[0]
        return [sample for samples, _ in outcomes for sample in samples]

    # -------------------------------------------------------------------------
    async def _weather_grid_batch(
        self,
        batch: list[tuple[float, float]],
        past_days: int,
        forecast_days: int = 1,
        window: tuple[datetime, datetime] | None = None,
        extra_variables: tuple[str, ...] = (),
    ) -> list[dict[str, Any] | None]:
        params = {
            "latitude": ",".join(f"{lat:.5f}" for lat, _ in batch),
            "longitude": ",".join(f"{lon:.5f}" for _, lon in batch),
            "current": "temperature_2m,precipitation",
            "hourly": ",".join((*self.WEATHER_GRID_VARIABLES, *extra_variables)),
            **(
                window_query_params(window)
                if window is not None
                else {
                    "past_days": str(max(0, min(14, past_days))),
                    "forecast_days": str(max(1, min(16, forecast_days))),
                    "timezone": "auto",
                }
            ),
        }
        payload = await self._fetch_json(
            endpoint=self.weather_base_url,
            params=params,
            provider_key="openmeteo_weather_grid",
        )
        locations = payload.get("locations", [payload])
        if not is_json_array(locations):
            raise OpenMeteoRequestError("Open-Meteo grid response is malformed.")
        # Locations come back in request order and carry grid-snapped
        # coordinates, so position is the only join key. Any other
        # cardinality would shift samples onto the wrong points.
        if len(locations) != len(batch):
            raise OpenMeteoRequestError(
                f"Open-Meteo grid returned {len(locations)} locations for {len(batch)} points."
            )
        return [item if is_json_object(item) else None for item in locations]

    # -------------------------------------------------------------------------
    async def get_weather_forecast(
        self,
        *,
        latitude: float,
        longitude: float,
        window: tuple[datetime, datetime] | None = None,
    ) -> dict[str, Any]:
        params = {
            "latitude": f"{latitude:.6f}",
            "longitude": f"{longitude:.6f}",
            "hourly": ",".join(self.WEATHER_VARIABLES),
            "current": ",".join(self.WEATHER_CURRENT_VARIABLES),
            **(
                window_query_params(window)
                if window is not None
                else {"forecast_days": "3", "timezone": "auto"}
            ),
        }
        payload = await self._fetch_json(
            endpoint=self.weather_base_url,
            params=params,
            provider_key="openmeteo_weather",
        )
        fetched_at = datetime.now(UTC).isoformat()
        hourly = json_object(payload.get("hourly"))
        timeline = list(hourly.get("time") or [])
        series = {
            name: self._series(hourly.get(name)) for name in self.WEATHER_VARIABLES
        }
        preview: list[dict[str, Any]] = []
        hourly_forecast: list[dict[str, Any]] = []
        for index in range(
            len(timeline) if window is not None else min(72, len(timeline))
        ):
            row = {"time": timeline[index]}
            row.update(
                {
                    name: values[index] if index < len(values) else None
                    for name, values in series.items()
                }
            )
            hourly_forecast.append(row)
            if len(preview) >= 6:
                continue
            preview.append(row)
        current = json_object(payload.get("current"))
        partial = self._is_partial(
            timeline=timeline,
            series=series,
            current=current,
            current_variables=self.WEATHER_CURRENT_VARIABLES,
        )
        result_status = self._result_status(
            timeline=timeline,
            current=current,
            variables=self.WEATHER_CURRENT_VARIABLES,
            partial=partial,
        )
        return {
            "provider": "openmeteo",
            "kind": "weather_forecast",
            "source_url": self.weather_base_url,
            "fetched_at": fetched_at,
            "result_status": result_status,
            "result_type": "metadata",
            "partial": partial,
            "latitude": latitude,
            "longitude": longitude,
            "timezone": payload.get("timezone"),
            "elevation": payload.get("elevation"),
            "current": current,
            "hourly_preview": preview,
            "hourly_forecast": hourly_forecast,
            "resolved_at": fetched_at,
            "observation_time": zoned_observation_time(current.get("time"), payload),
            "units": self._units(payload),
            "requested_variables": list(self.WEATHER_VARIABLES),
            "request_parameters": dict(params),
            "spatial_resolution": "point forecast",
            "coverage": {
                "type": "point",
                "latitude": latitude,
                "longitude": longitude,
            },
            "attribution": "Data from Open-Meteo",
        }

    # -------------------------------------------------------------------------
    async def get_air_quality_forecast(
        self,
        *,
        latitude: float,
        longitude: float,
        window: tuple[datetime, datetime] | None = None,
    ) -> dict[str, Any]:
        params = {
            "latitude": f"{latitude:.6f}",
            "longitude": f"{longitude:.6f}",
            "hourly": ",".join(self.AIR_QUALITY_VARIABLES),
            # The first hour becomes the map observation. Calendar days start
            # at local midnight, while forecast_hours starts at the current hour.
            **(
                window_query_params(window)
                if window is not None
                else {"timezone": "auto", "forecast_hours": "72"}
            ),
        }
        payload = await self._fetch_json(
            endpoint=self.air_quality_base_url,
            params=params,
            provider_key="openmeteo_air_quality",
        )
        fetched_at = datetime.now(UTC).isoformat()
        hourly = json_object(payload.get("hourly"))
        timeline = list(hourly.get("time") or [])
        pollutants = {
            name: self._series(hourly.get(name)) for name in self.AIR_QUALITY_VARIABLES
        }
        preview: list[dict[str, Any]] = []
        hourly_forecast: list[dict[str, Any]] = []
        for index in range(
            len(timeline) if window is not None else min(72, len(timeline))
        ):
            row: dict[str, Any] = {"time": timeline[index]}
            for key, values in pollutants.items():
                row[key] = values[index] if index < len(values) else None
            hourly_forecast.append(row)
            if len(preview) < 6:
                preview.append(row)
        partial = any(len(values) < len(timeline) for values in pollutants.values())
        if window is None and preview:
            partial |= any(preview[0][key] is None for key in pollutants)
        result_status = "ok" if timeline else "valid_empty"
        if partial and timeline:
            result_status = "partial"
        return {
            "provider": "openmeteo",
            "kind": "air_quality_forecast",
            "source_url": self.air_quality_base_url,
            "fetched_at": fetched_at,
            "result_status": result_status,
            "result_type": "metadata",
            "partial": partial,
            "latitude": latitude,
            "longitude": longitude,
            "timezone": payload.get("timezone"),
            "elevation": payload.get("elevation"),
            "current": preview[0] if window is None and preview else {},
            "hourly_preview": preview,
            "hourly_forecast": hourly_forecast,
            "resolved_at": fetched_at,
            "observation_time": zoned_observation_time(preview[0].get("time"), payload)
            if preview
            else None,
            "units": self._units(payload),
            "requested_variables": list(self.AIR_QUALITY_VARIABLES),
            "request_parameters": dict(params),
            "spatial_resolution": "point forecast",
            "coverage": {
                "type": "point",
                "latitude": latitude,
                "longitude": longitude,
            },
            "attribution": "Data from Open-Meteo",
        }

    # -------------------------------------------------------------------------
    async def get_elevation(
        self, *, latitude: float, longitude: float
    ) -> dict[str, Any]:
        params = {
            "latitude": f"{latitude:.6f}",
            "longitude": f"{longitude:.6f}",
        }
        payload = await self._fetch_json(
            endpoint=self.elevation_base_url,
            params=params,
            provider_key="openmeteo_elevation",
        )
        fetched_at = datetime.now(UTC).isoformat()
        raw_elevations = payload.get("elevation")
        if raw_elevations is not None and not isinstance(raw_elevations, list):
            raise OpenMeteoRequestError(
                "Open-Meteo elevation response field must be an array."
            )
        elevations = json_array(raw_elevations)
        raw_elevation = elevations[0] if elevations else None
        if raw_elevation is None:
            elevation = None
        elif (
            isinstance(raw_elevation, (int, float))
            and not isinstance(raw_elevation, bool)
            and math.isfinite(float(raw_elevation))
        ):
            elevation = float(raw_elevation)
        else:
            raise OpenMeteoRequestError(
                "Open-Meteo elevation response must contain a finite numeric value."
            )
        return {
            "provider": "openmeteo",
            "kind": "terrain_elevation",
            "source_url": self.elevation_base_url,
            "fetched_at": fetched_at,
            "result_status": "ok" if elevation is not None else "valid_empty",
            "result_type": "metadata",
            "partial": False,
            "latitude": latitude,
            "longitude": longitude,
            "elevation": elevation,
            "resolved_at": fetched_at,
            "observation_time": None,
            "units": {"elevation": "m"},
            "requested_variables": ["elevation"],
            "request_parameters": dict(params),
            "spatial_resolution": "90 m Copernicus DEM GLO-90",
            "coverage": {
                "type": "point",
                "latitude": latitude,
                "longitude": longitude,
            },
            "attribution": "Data from Open-Meteo; Copernicus DEM GLO-90",
        }

    # -------------------------------------------------------------------------
    @staticmethod
    def _units(payload: dict[str, Any]) -> dict[str, str]:
        units: dict[str, str] = {}
        for key in ("current_units", "hourly_units"):
            declared = json_object(payload.get(key))
            for name, unit in declared.items():
                if isinstance(unit, str) and unit.strip():
                    units.setdefault(name, unit.strip())
        return units

    # -------------------------------------------------------------------------
    @staticmethod
    def _series(value: object) -> list[Any]:
        return list(json_array(value))

    # -------------------------------------------------------------------------
    @staticmethod
    def _is_partial(
        *,
        timeline: list[Any],
        series: dict[str, list[Any]],
        current: dict[str, Any],
        current_variables: tuple[str, ...],
    ) -> bool:
        has_current_data = any(
            current.get(name) is not None for name in current_variables
        )
        if not timeline and not has_current_data:
            return False
        if timeline and any(len(values) < len(timeline) for values in series.values()):
            return True
        return any(
            name not in current or current.get(name) is None
            for name in current_variables
        )

    # -------------------------------------------------------------------------
    @staticmethod
    def _result_status(
        *,
        timeline: list[Any],
        current: dict[str, Any],
        variables: tuple[str, ...],
        partial: bool,
    ) -> str:
        if timeline:
            return "partial" if partial else "ok"
        if any(current.get(name) is not None for name in variables):
            return "partial"
        return "valid_empty"

    # -------------------------------------------------------------------------
    async def _fetch_json(
        self, *, endpoint: str, params: dict[str, str], provider_key: str
    ) -> dict[str, Any]:
        cache_key = f"{provider_key}:{urlencode(sorted(params.items()))}"
        cached = self._cache_get(cache_key)
        if cached is not None:
            return cached
        delay, slot, previous = self._reserve_rate_limit_slot(provider_key)
        if delay > 0:
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                self._release_rate_limit_slot(provider_key, slot, previous)
                raise
        data = await self._get_json(endpoint=endpoint, params=params)
        self._cache_set(cache_key, data)
        return data

    # -------------------------------------------------------------------------
    async def _get_json(
        self, *, endpoint: str, params: dict[str, str]
    ) -> dict[str, Any]:
        try:
            response = await async_http_client().get(
                endpoint,
                params=params,
                headers={"User-Agent": self.user_agent},
                timeout=self.timeout_s,
            )
        except httpx.HTTPError as exc:
            raise OpenMeteoRequestError(f"Open-Meteo request failed: {exc}") from exc
        if response.status_code == 429:
            raise OpenMeteoRateLimitError(
                "Open-Meteo rate limit reached.",
                retry_after_seconds=parse_retry_after(
                    response.headers.get("Retry-After")
                ),
            )
        if not response.is_success:
            raise OpenMeteoRequestError(
                f"Open-Meteo request failed: HTTP {response.status_code}{self._error_reason(response)}",
                status_code=response.status_code,
            )
        try:
            data = response.json()
        except ValueError as exc:
            raise OpenMeteoRequestError(
                "Open-Meteo response was not valid JSON."
            ) from exc
        if is_json_array(data):
            data = {"locations": data}
        if not is_json_object(data):
            raise OpenMeteoRequestError("Open-Meteo response payload is malformed.")
        return data

    # -------------------------------------------------------------------------
    @staticmethod
    def _error_reason(response: httpx.Response) -> str:
        """Open-Meteo explains rejected queries in a JSON ``reason`` field."""

        try:
            body = response.json()
        except ValueError:
            return ""
        reason = body.get("reason") if is_json_object(body) else None
        return f": {reason[:200]}" if isinstance(reason, str) and reason else ""

    # -------------------------------------------------------------------------
    def _cache_get(self, cache_key: str) -> dict[str, Any] | None:
        with self._lock:
            cached = self._cache.get(cache_key)
            if cached is None:
                return None
            ts, payload = cached
            if time.time() - ts > self.cache_ttl_s:
                self._cache.pop(cache_key, None)
                return None
            return dict(payload)

    # -------------------------------------------------------------------------
    def _cache_set(self, cache_key: str, payload: dict[str, Any]) -> None:
        now = time.time()
        with self._lock:
            for expired in [
                key
                for key, (ts, _) in self._cache.items()
                if now - ts > self.cache_ttl_s
            ]:
                del self._cache[expired]
            # Re-inserting keeps dict order equal to insertion age.
            self._cache.pop(cache_key, None)
            self._cache[cache_key] = (now, payload)
            while len(self._cache) > OPENMETEO_CACHE_MAX_ENTRIES:
                del self._cache[next(iter(self._cache))]

    # -------------------------------------------------------------------------
    def _reserve_rate_limit_slot(self, key: str) -> tuple[float, float, float | None]:
        # Reserve the slot under the lock so concurrent callers queue behind
        # each other instead of reading the same previous call time. Returns
        # the delay until the slot, the slot and the value it replaced.
        with self._lock:
            now = time.monotonic()
            previous = self._last_call_by_key.get(key)
            slot = max(
                now,
                (-math.inf if previous is None else previous)
                + self.min_call_interval_s,
            )
            self._last_call_by_key[key] = slot
        return slot - now, slot, previous

    # -------------------------------------------------------------------------
    def _release_rate_limit_slot(
        self, key: str, slot: float, previous: float | None
    ) -> None:
        # A cancelled caller never sends; free its slot unless a later caller
        # has already queued behind it.
        with self._lock:
            if self._last_call_by_key.get(key) != slot:
                return
            if previous is None:
                self._last_call_by_key.pop(key, None)
            else:
                self._last_call_by_key[key] = previous

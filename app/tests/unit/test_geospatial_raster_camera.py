from __future__ import annotations
from tests.conftest import run_async_in_thread
from server.services.geospatial.providers.base import (
    ProviderRequest,
    ProviderAuthError,
    ProviderRateLimitError,
    ProviderUnavailableError,
    ProviderMalformedPayloadError,
)
from server.services.geospatial.providers.rainviewer import RainViewerProvider
from server.services.geospatial.providers.tomtom import TomTomProvider
from server.services.geospatial.providers.openmeteo import OpenMeteoProvider
from server.services.geospatial.providers._request import grid_points
from server.services.geospatial.openmeteo import (
    OpenMeteoRateLimitError,
    OpenMeteoRequestError,
    OpenMeteoService,
)
from server.services.geospatial.land_mask import country_shapes, land_mask
from server.services.geospatial.providers import http as provider_http
from server.services.catalog.loader import find_macro_region_entry, load_macro_regions
from shapely.geometry import Point
from urllib.parse import urlencode
from unittest.mock import patch
import pytest
import asyncio
import httpx
import json
import time
from datetime import UTC, datetime, timedelta
from server.services.geospatial.providers.local_open_data import LocalOpenDataProvider
from server.services.geospatial.providers.windy_webcams import WindyWebcamsProvider
from server.services.geospatial.cache import GeospatialCache
from server.services.geospatial.rainviewer import (
    RainViewerRequestError,
    RainViewerService,
)
from server.services.geospatial.providers.openchargemap import OpenChargeMapProvider

# --- test_geospatial_raster_and_secret_providers.py ---


###############################################################################
def test_tomtom_traffic_flow_keeps_key_server_side() -> None:
    response = run_async_in_thread(
        TomTomProvider(api_key="tomtom-secret").fetch(
            ProviderRequest(capability_id="tomtom_traffic_flow")
        )
    )

    assert response.payload["credentialPolicy"] == "server-side-only"
    assert "tomtom-secret" not in str(response.payload)


# --- test_geospatial_weather_sampling.py ---


###############################################################################
class _OpenMeteoService:
    # -------------------------------------------------------------------------
    async def get_weather_forecast(self, *, latitude: float, longitude: float):
        return {
            "kind": "weather_forecast",
            "latitude": latitude,
            "longitude": longitude,
            "current": {
                "wind_speed_10m": 7,
                "wind_direction_10m": 270,
                "surface_pressure": 1008,
                "relative_humidity_2m": 55,
            },
            "hourly_preview": [],
            "attribution": "Data from Open-Meteo",
        }

    # -------------------------------------------------------------------------
    async def get_air_quality_forecast(self, *, latitude: float, longitude: float):
        return {
            "kind": "air_quality_forecast",
            "latitude": latitude,
            "longitude": longitude,
            "hourly_preview": [{"pm2_5": 8, "pm10": 12}],
            "attribution": "Data from Open-Meteo",
        }


###############################################################################
def test_openmeteo_wind_sampling_emits_arrow_metadata() -> None:
    response = run_async_in_thread(
        OpenMeteoProvider(service=_OpenMeteoService()).fetch(  # type: ignore[arg-type]
            ProviderRequest(
                capability_id="openmeteo_pressure_humidity_wind",
                params={"latitude": 41.9, "longitude": 12.5},
            )
        )
    )

    feature = response.payload["features"][0]
    assert response.payload["renderingMode"] == "clustered-points"
    assert feature["metadata"]["windArrow"] == {"speed": 7, "direction": 270}


###############################################################################
@pytest.mark.parametrize(
    "bbox", [(-180, -85, 180, 85), (-25, 34, 45, 72), (8, 45, 8.1, 70)]
)
def test_weather_grid_cap_and_interior_centres(bbox):
    points, spacing, excluded = grid_points(bbox)
    assert 1 <= len(points) <= 100 and spacing > 0 and excluded == 0
    assert all(
        bbox[0] < lon < bbox[2] and bbox[1] < lat < bbox[3] for lat, lon in points
    )


###############################################################################
def test_region_mask_excludes_sea_and_non_member_land():
    europe = find_macro_region_entry("Europe")
    assert europe is not None
    mask = land_mask(europe.bbox, europe.countries)
    inside = {
        name: mask.contains(Point(lon, lat))
        for name, (lon, lat) in {
            "Lisbon": (-9.14, 38.72),
            "Warsaw": (21.01, 52.23),
            "Rabat": (-6.84, 34.02),
            "Ankara": (32.85, 39.93),
            "Tunis": (10.18, 36.8),
            "Bay of Biscay": (-5.0, 45.5),
        }.items()
    }
    assert inside == {
        "Lisbon": True,
        "Warsaw": True,
        "Rabat": False,
        "Ankara": False,
        "Tunis": False,
        "Bay of Biscay": False,
    }
    points, spacing, excluded = grid_points(europe.bbox, 300, mask)
    assert 255 <= len(points) <= 300 and excluded > 0 and spacing < 3
    assert all(mask.contains(Point(lon, lat)) for lat, lon in points)


###############################################################################
def test_macro_region_members_have_shapes():
    shapes = country_shapes()
    assert all(
        code in shapes for region in load_macro_regions() for code in region.countries
    )


###############################################################################
@pytest.mark.asyncio
async def test_weather_grid_region_refinement_future_hours_and_provenance():
    requested: list[list[tuple[float, float]]] = []

    ###############################################################################
    class Service:
        weather_base_url = "https://api.open-meteo.com/v1/forecast"

        # -------------------------------------------------------------------------
        async def get_weather_grid(
            self, points, past_days, extra_variables=(), failure_reasons=None
        ):
            requested.append(points)
            row = {
                "elevation": 0,
                "current": {"time": "2026-10-20T12:00", "temperature_2m": 30},
                "hourly": {
                    "time": [
                        "2026-10-20T11:00",
                        "2026-10-20T12:00",
                        "2026-10-20T13:00",
                    ],
                    "temperature_2m": [28, 30, 99],
                    "precipitation": [2, 3, 100],
                },
            }
            return [{**row, "current": {}}] + [row for _ in points[1:]]

    europe = find_macro_region_entry("Europe")
    assert europe is not None
    result = await OpenMeteoProvider(service=Service()).fetch(
        ProviderRequest(
            capability_id="openmeteo_weather_forecast",
            bbox=europe.bbox,
            params={"sampling": "area", "macro_region": "Europe"},
        )
    )
    features = result.payload["features"]
    mask = land_mask(europe.bbox, europe.countries)
    # Elevation zero is no longer treated as sea; the region mask decides.
    assert all(
        mask.contains(Point(lon, lat)) for batch in requested for lat, lon in batch
    )
    assert (
        features[0]["precipitation_sum_mm"] == 5
        and features[0]["temperature_2m_max_c"] == 30
    )
    assert len(requested) == 2 and 0 < len(requested[1]) <= 80
    assert {f["sample_stage"] for f in features} == {"coarse", "refined"}
    assert (
        result.coverage["region"] == "Europe"
        and result.coverage["excluded_outside_region_points"] > 0
    )
    assert result.coverage["refined_point_count"] == len(requested[1]) - 1
    assert result.coverage["value_kind"] == "model_estimate"
    assert result.result_status == "partial"
    assert result.units["precipitation_sum_mm"] == "mm"


###############################################################################
@pytest.mark.asyncio
async def test_weather_grid_country_mask_excludes_neighbouring_countries():
    requested: list[tuple[float, float]] = []

    ###############################################################################
    class Service:
        weather_base_url = "https://api.open-meteo.com/v1/forecast"

        # -------------------------------------------------------------------------
        async def get_weather_grid(
            self, points, past_days, extra_variables=(), failure_reasons=None
        ):
            requested.extend(points)
            row = {
                "elevation": 0,
                "current": {"time": "2026-10-20T12:00", "temperature_2m": 10},
                "hourly": {
                    "time": ["2026-10-20T12:00"],
                    "temperature_2m": [10],
                    "precipitation": [0],
                },
            }
            return [row for _ in points]

    result = await OpenMeteoProvider(service=Service()).fetch(
        ProviderRequest(
            capability_id="openmeteo_weather_forecast",
            bbox=(5.96, 45.82, 10.49, 47.81),
            params={"sampling": "area", "mask_countries": ["CH"]},
        )
    )
    mask = land_mask((5.96, 45.82, 10.49, 47.81), ("CH",))
    assert requested and all(mask.contains(Point(lon, lat)) for lat, lon in requested)
    assert result.coverage["mask_countries"] == ["CH"]
    assert result.coverage["excluded_outside_region_points"] > 0


###############################################################################
@pytest.mark.asyncio
async def test_weather_grid_batches_requests_under_8kb():
    service = OpenMeteoService()
    calls = []

    def get_json(**kwargs):
        calls.append(kwargs)
        return {
            "locations": [{"elevation": 10}]
            * len(kwargs["params"]["latitude"].split(","))
        }

    with patch.object(service, "_get_json", side_effect=get_json):
        points, _, _ = grid_points(
            (-180, -85, 180, 85), 300, land_mask((-180, -85, 180, 85))
        )
        result = await service.get_weather_grid(points, 30)
    assert len(result) == len(points) and len(calls) == 3
    assert all(call["params"]["past_days"] == "14" for call in calls)
    assert all(
        len(call["endpoint"] + "?" + urlencode(call["params"])) < 8192 for call in calls
    )


###############################################################################
def _grid_sample(latitude: float, *, stamp: str = "2026-10-20T12:00") -> dict:
    return {
        "latitude": latitude,
        "current": {"time": "2026-10-20T12:00", "temperature_2m": 20},
        "hourly": {
            "time": [stamp],
            "temperature_2m": [20],
            "precipitation": [latitude],
        },
    }


###############################################################################
@pytest.mark.asyncio
async def test_weather_grid_keeps_points_aligned_when_a_batch_is_short_or_fails():
    points = [(float(index), 0.0) for index in range(250)]

    def get_json(**kwargs):
        latitudes = [float(value) for value in kwargs["params"]["latitude"].split(",")]
        if latitudes[0] == 100.0:
            # Short middle batch: positional alignment would shift samples.
            return {"locations": [_grid_sample(latitude) for latitude in latitudes[1:]]}
        if latitudes[0] == 200.0:
            raise OpenMeteoRequestError("boom")
        return {"locations": [_grid_sample(latitude) for latitude in latitudes]}

    service = OpenMeteoService(grid_batch_concurrency=3)
    with patch.object(service, "_get_json", side_effect=get_json):
        samples = await service.get_weather_grid(points, 0)
    assert len(samples) == len(points)
    assert all(
        samples[i] is not None and samples[i]["latitude"] == points[i][0]
        for i in range(100)
    )
    assert all(sample is None for sample in samples[100:])
    # A fresh service: the first call cached its successful batch.
    service = OpenMeteoService(grid_batch_concurrency=3)
    with patch.object(service, "_get_json", side_effect=OpenMeteoRequestError("down")):
        with pytest.raises(OpenMeteoRequestError):
            await service.get_weather_grid(points, 0)


###############################################################################
@pytest.mark.asyncio
async def test_weather_grid_bounds_concurrency_and_stops_on_rate_limit():
    in_flight = max_in_flight = 0

    async def get_json(**kwargs):
        nonlocal in_flight, max_in_flight
        in_flight += 1
        max_in_flight = max(max_in_flight, in_flight)
        # Longer than the rate interval, so permitted batches overlap.
        await asyncio.sleep(0.2)
        in_flight -= 1
        return {"locations": [{}] * len(kwargs["params"]["latitude"].split(","))}

    points = [(float(index), 0.0) for index in range(400)]
    service = OpenMeteoService(grid_batch_concurrency=2)
    with patch.object(service, "_get_json", side_effect=get_json):
        assert len(await service.get_weather_grid(points, 0)) == 400
    assert max_in_flight == 2
    calls = []

    def rate_limited(**kwargs):
        calls.append(kwargs)
        raise OpenMeteoRateLimitError("slow down", retry_after_seconds=30)

    service = OpenMeteoService(grid_batch_concurrency=1)
    with patch.object(service, "_get_json", side_effect=rate_limited):
        with pytest.raises(OpenMeteoRateLimitError):
            await service.get_weather_grid(points, 0)
    assert len(calls) == 1


###############################################################################
def test_openmeteo_rate_slots_are_reserved_atomically():
    service = OpenMeteoService(min_call_interval_s=0.1)
    with patch(
        "server.services.geospatial.openmeteo.time.monotonic", return_value=50.0
    ):
        delays = [service._reserve_rate_limit_slot("grid")[0] for _ in range(3)]
    assert delays == pytest.approx([0.0, 0.1, 0.2])


###############################################################################
@pytest.mark.asyncio
async def test_openmeteo_cancelled_rate_wait_releases_its_slot():
    service = OpenMeteoService(min_call_interval_s=5)
    service._reserve_rate_limit_slot("grid")
    waiter = asyncio.create_task(
        service._fetch_json(
            endpoint="https://weather.example", params={}, provider_key="grid"
        )
    )
    await asyncio.sleep(0.01)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    # Without the release the next caller would queue a second interval out.
    assert service._reserve_rate_limit_slot("grid")[0] <= 5


###############################################################################
def test_openmeteo_cache_sweeps_expired_entries_and_stays_bounded(monkeypatch):
    monkeypatch.setattr(
        "server.services.geospatial.openmeteo.OPENMETEO_CACHE_MAX_ENTRIES", 3
    )
    service = OpenMeteoService(cache_ttl_s=60)
    with patch("server.services.geospatial.openmeteo.time.time", return_value=0.0):
        service._cache_set("old", {})
    with patch("server.services.geospatial.openmeteo.time.time", return_value=100.0):
        service._cache_set("a", {})
        service._cache_set("b", {})
        assert list(service._cache) == ["a", "b"]
        service._cache_set("c", {})
        service._cache_set("d", {})
    assert list(service._cache) == ["b", "c", "d"]


###############################################################################
@pytest.mark.asyncio
async def test_openmeteo_http_maps_statuses_and_normalizes_arrays(monkeypatch):
    responses = {
        "array": httpx.Response(200, json=[{"elevation": 1}]),
        "limited": httpx.Response(429, headers={"Retry-After": "7"}),
        "down": httpx.Response(503),
        "garbled": httpx.Response(200, content=b"not json"),
    }
    agents = set()

    def handler(request: httpx.Request) -> httpx.Response:
        agents.add(request.headers["User-Agent"])
        case = request.url.params["case"]
        if case == "offline":
            raise httpx.ConnectError("offline", request=request)
        return responses[case]

    service = OpenMeteoService(user_agent="aegis-test")

    async def get(case):
        return await service._get_json(
            endpoint="https://weather.example/forecast",
            params={"case": case},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        monkeypatch.setattr(provider_http, "_ASYNC_HTTP_CLIENT", client)
        assert await get("array") == {"locations": [{"elevation": 1}]}
        with pytest.raises(OpenMeteoRateLimitError) as limited:
            await get("limited")
        assert limited.value.retry_after_seconds == 7
        for case in ("down", "garbled", "offline"):
            with pytest.raises(OpenMeteoRequestError) as error:
                await get(case)
            assert not isinstance(error.value, OpenMeteoRateLimitError)
    assert agents == {"aegis-test"}


###############################################################################
@pytest.mark.asyncio
async def test_weather_grid_rate_limit_cancels_waiting_and_in_flight_batches():
    release = asyncio.Event()

    async def get_json(**kwargs):
        if kwargs["params"]["latitude"].startswith("0.00000"):
            await asyncio.sleep(0.05)
            raise OpenMeteoRateLimitError("slow down", retry_after_seconds=30)
        await release.wait()
        return {"locations": [{}] * len(kwargs["params"]["latitude"].split(","))}

    points = [(float(index), 0.0) for index in range(300)]
    service = OpenMeteoService(grid_batch_concurrency=3)
    started = time.monotonic()
    try:
        with patch.object(service, "_get_json", side_effect=get_json):
            with pytest.raises(OpenMeteoRateLimitError):
                await service.get_weather_grid(points, 0)
        # In-flight siblings are cancelled, not awaited to completion, and
        # no batch task outlives the call.
        assert time.monotonic() - started < 2
        assert asyncio.all_tasks() == {asyncio.current_task()}
    finally:
        release.set()
    # A batch still waiting for its rate slot never sends its request.
    calls = []

    def rate_limited(**kwargs):
        calls.append(kwargs)
        raise OpenMeteoRateLimitError("slow down")

    service = OpenMeteoService(grid_batch_concurrency=2, min_call_interval_s=5)
    with patch.object(service, "_get_json", side_effect=rate_limited):
        with pytest.raises(OpenMeteoRateLimitError):
            await service.get_weather_grid(points[:200], 0)
    assert len(calls) == 1


###############################################################################
class _GridService:
    weather_base_url = "https://api.open-meteo.com/v1/forecast"

    def __init__(self, coarse, refined):
        self.stages = [coarse, refined]

    async def get_weather_grid(
        self, points, past_days, extra_variables=(), failure_reasons=None
    ):
        stage = self.stages.pop(0)
        if isinstance(stage, Exception):
            raise stage
        return stage(points)


###############################################################################
def _grid_request() -> ProviderRequest:
    return ProviderRequest(
        capability_id="openmeteo_weather_forecast",
        bbox=(8.0, 45.0, 10.0, 47.0),
        params={"sampling": "area"},
    )


###############################################################################
@pytest.mark.asyncio
async def test_weather_grid_counts_every_missing_sample_across_both_stages():
    def coarse(points):
        samples = [_grid_sample(lat) for lat, _ in points]
        samples[1] = None
        samples[2] = _grid_sample(points[2][0], stamp="not-a-time")
        return samples

    result = await OpenMeteoProvider(
        service=_GridService(coarse, OpenMeteoRequestError("x"))
    ).fetch(_grid_request())
    coverage = result.coverage
    assert result.result_status == "partial" and result.partial
    assert (
        coverage["refinement_requested_point_count"] > 0
        and coverage["refined_point_count"] == 0
    )
    assert coverage["point_count"] + coverage["missing_point_count"] == (
        coverage["requested_point_count"] + coverage["refinement_requested_point_count"]
    )
    # Each feature keeps the coordinates of the point it was sampled for.
    assert all(
        f["precipitation_sum_mm"] == f["latitude"] for f in result.payload["features"]
    )

    def complete(points):
        return [_grid_sample(lat) for lat, _ in points]

    def short(points):
        return complete(points)[1:]

    result = await OpenMeteoProvider(service=_GridService(complete, short)).fetch(
        _grid_request()
    )
    assert (
        result.result_status == "partial"
        and result.coverage["refined_point_count"] == 0
    )
    assert (
        result.coverage["missing_point_count"]
        == result.coverage["refinement_requested_point_count"]
    )


###############################################################################
@pytest.mark.asyncio
async def test_weather_grid_without_usable_samples_is_a_failure_not_empty():
    def unusable(points):
        return [_grid_sample(lat, stamp="bad") for lat, _ in points]

    with pytest.raises(ProviderUnavailableError):
        await OpenMeteoProvider(service=_GridService(unusable, unusable)).fetch(
            _grid_request()
        )


###############################################################################
@pytest.mark.asyncio
async def test_weather_grid_refinement_rate_limit_propagates_with_retry_after():
    def samples(points):
        return [_grid_sample(lat) for lat, _ in points]

    limited = OpenMeteoRateLimitError("slow down", retry_after_seconds=30)
    with pytest.raises(ProviderRateLimitError) as error:
        await OpenMeteoProvider(service=_GridService(samples, limited)).fetch(
            _grid_request()
        )
    assert error.value.retry_after_seconds == 30


###############################################################################
@pytest.mark.asyncio
async def test_weather_grid_counts_malformed_measurements_as_missing():
    def coarse(points):
        samples = [_grid_sample(lat) for lat, _ in points]
        samples[0]["hourly"]["precipitation"] = None
        # An aware stamp cannot be ordered against the naive current time.
        samples[1]["hourly"]["time"] = ["2026-10-20T12:00+00:00"]
        return samples

    def refined(points):
        return [_grid_sample(lat) for lat, _ in points]

    result = await OpenMeteoProvider(service=_GridService(coarse, refined)).fetch(
        _grid_request()
    )
    assert result.partial and result.coverage["missing_point_count"] == 2


###############################################################################
@pytest.mark.asyncio
@pytest.mark.parametrize(("available_hours", "covered"), [(72, True), (36, False)])
async def test_weather_grid_forecast_window_sums_only_window_hours_in_utc(
    available_hours, covered
):
    midnight = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    start, end = midnight + timedelta(days=1), midnight + timedelta(days=2)
    # Open-Meteo times are local to the point (UTC+1) and hour-ending.
    local_hours = [
        (midnight + timedelta(hours=hour + 1)).replace(tzinfo=None)
        for hour in range(available_hours)
    ]
    requested: list[tuple[datetime, datetime] | None] = []

    ###############################################################################
    class Service:
        weather_base_url = "https://api.open-meteo.com/v1/forecast"

        # -------------------------------------------------------------------------
        async def get_weather_grid(
            self,
            points,
            past_days,
            forecast_days=None,
            window=None,
            extra_variables=(),
            failure_reasons=None,
        ):
            requested.append(window)
            sample = {
                "utc_offset_seconds": 3600,
                "current": {
                    "time": local_hours[0].isoformat(timespec="minutes"),
                    "temperature_2m": 10,
                },
                "hourly": {
                    "time": [
                        stamp.isoformat(timespec="minutes") for stamp in local_hours
                    ],
                    "temperature_2m": [10] * available_hours,
                    "precipitation": [1] * available_hours,
                },
            }
            return [sample for _ in points]

    request = ProviderRequest(
        capability_id="openmeteo_weather_forecast",
        bbox=(8.0, 45.0, 10.0, 47.0),
        time=start,
        params={"sampling": "area", "end_time_iso": end.isoformat()},
    )
    result = await OpenMeteoProvider(service=Service()).fetch(request)

    # The exact requested dates are asked of the endpoint, not a rolling span.
    assert requested and all(window == (start, end) for window in requested)
    feature = result.payload["features"][0]
    selected_hours = min(available_hours, 49) - 25
    assert feature["precipitation_sum_mm"] == selected_hours
    assert feature["window_start_utc"] == (start + timedelta(hours=1)).isoformat()
    assert datetime.fromisoformat(feature["window_end_utc"]) <= end
    assert result.coverage["temporal_scope_satisfied"] is covered


# --- test_geospatial_webcam_provider.py ---


###############################################################################
def test_windy_webcam_provider_builds_bbox_camera_request() -> None:
    calls: list[tuple[str, dict[str, str] | None]] = []

    async def fetcher(url: str, headers: dict[str, str] | None = None):
        calls.append((url, headers))
        return {"webcams": []}

    response = run_async_in_thread(
        WindyWebcamsProvider(api_key="windy-test", fetcher=fetcher).fetch(
            ProviderRequest(
                capability_id="windy_webcams",
                bbox=(7.0, 45.0, 7.5, 45.5),
                params={"live": True, "camera_type": "traffic"},
            )
        )
    )

    assert "bbox=45.5,7.5,45.0,7.0" in calls[0][0]
    assert "categories=traffic" in calls[0][0]
    assert calls[0][1] == {"x-windy-api-key": "windy-test"}
    assert response.payload["renderingMode"] == "camera-points"


###############################################################################
def test_windy_webcam_live_failure_after_descriptor_is_not_reported_stale() -> None:

    async def fetcher(url: str, headers: dict[str, str] | None = None):
        raise RuntimeError("upstream failure")

    provider = WindyWebcamsProvider(api_key="windy-test", fetcher=fetcher)
    request = ProviderRequest(
        capability_id="windy_webcams", bbox=(7.0, 45.0, 7.5, 45.5)
    )
    run_async_in_thread(provider.fetch(request))

    with pytest.raises(RuntimeError):
        run_async_in_thread(
            provider.fetch(
                ProviderRequest(
                    capability_id="windy_webcams",
                    bbox=(7.0, 45.0, 7.5, 45.5),
                    params={"live": True},
                )
            )
        )


###############################################################################
def test_local_open_data_camera_template_fetches_configured_source() -> None:
    async def fetcher(url: str, headers: dict[str, str] | None = None):
        return {
            "cameras": [
                {
                    "id": "dot-1",
                    "name": "Main Street",
                    "latitude": 41.9,
                    "longitude": 12.5,
                    "officialUrl": "https://agency.example/cameras/dot-1",
                }
            ]
        }

    response = run_async_in_thread(
        LocalOpenDataProvider(
            source_map={"dot_traffic_cameras": "https://agency.example/cameras.json"},
            fetcher=fetcher,
        ).fetch(ProviderRequest(capability_id="dot_traffic_cameras"))
    )

    assert response.payload["renderingMode"] == "camera-points"
    assert response.payload["features"][0]["id"] == "dot-1"
    assert response.payload["features"][0]["properties"]["officialUrl"].startswith(
        "https://"
    )


# --- test_geospatial_camera_permissions.py ---


###############################################################################
def test_webcam_embedding_requires_explicit_provider_permission() -> None:
    async def fetcher(url: str, headers: dict[str, str] | None = None):
        return {
            "webcams": [
                {
                    "webcamId": "cam-1",
                    "title": "Allowed",
                    "location": {"latitude": 1.0, "longitude": 2.0},
                    "urls": {"detail": "https://example.test/allowed"},
                    "player": {
                        "embeddingAllowed": True,
                        "day": {"url": "https://example.test/embed"},
                    },
                },
                {
                    "webcamId": "cam-2",
                    "title": "Denied",
                    "location": {"latitude": 1.0, "longitude": 2.1},
                    "urls": {"detail": "https://example.test/denied"},
                    "player": {"day": {"url": "https://example.test/noembed"}},
                },
            ]
        }

    response = run_async_in_thread(
        WindyWebcamsProvider(api_key="windy-test", fetcher=fetcher).fetch(
            ProviderRequest(capability_id="windy_webcams", params={"live": True})
        )
    )

    allowed, denied = response.payload["features"]
    assert allowed["embedding_allowed"] is True
    assert allowed["embed_url"] == "https://example.test/embed"
    assert denied["embedding_allowed"] is False
    assert denied["embed_url"] is None


# --- test_geospatial_camera_staleness.py ---


###############################################################################
def test_webcam_provider_marks_stale_and_expired_previews() -> None:
    async def fetcher(url: str, headers: dict[str, str] | None = None):
        return {
            "webcams": [
                {
                    "webcamId": "cam-1",
                    "title": "Old camera",
                    "location": {"latitude": 1.0, "longitude": 2.0},
                    "urls": {"detail": "https://example.test/cam"},
                    "images": {
                        "current": {
                            "url": "https://example.test/expired.jpg",
                            "expiresAt": "2000-01-01T00:00:00Z",
                        }
                    },
                    "lastUpdatedOn": "2000-01-01T00:00:00Z",
                }
            ]
        }

    response = run_async_in_thread(
        WindyWebcamsProvider(api_key="windy-test", fetcher=fetcher).fetch(
            ProviderRequest(capability_id="windy_webcams", params={"live": True})
        )
    )

    feature = response.payload["features"][0]
    assert feature["stale"] is True
    assert feature["preview_image_url"] is None
    assert feature["metadata"]["preview_expired"] is True


# --- test_rainviewer_provider.py ---


###############################################################################
class _Clock:
    # -------------------------------------------------------------------------
    def __init__(self) -> None:
        self.value = 0.0

    # -------------------------------------------------------------------------
    def __call__(self) -> float:
        return self.value


###############################################################################
class _RainViewerService:
    # -------------------------------------------------------------------------
    def __init__(
        self, payload: dict[str, object] | None = None, *, fail: bool = False
    ) -> None:
        self.payload = payload or {
            "tile_url_template": "https://tiles.test/{z}/{x}/{y}.png",
            "latest_time": 123,
            "frame_count": 2,
            "resolved_at": "2026-05-11T00:00:00+00:00",
            "attribution": "RainViewer",
        }
        self.fail = fail
        self.calls = 0

    # -------------------------------------------------------------------------
    async def get_latest_radar_metadata(self) -> dict[str, object]:
        self.calls += 1
        if self.fail:
            raise RainViewerRequestError("offline")
        return self.payload


###############################################################################
def test_rainviewer_provider_returns_resolved_raster_tile_payload() -> None:
    service = _RainViewerService()
    provider = RainViewerProvider(service=service)  # type: ignore[arg-type]

    response = run_async_in_thread(
        provider.fetch(ProviderRequest(capability_id="rainviewer_precipitation_radar"))
    )

    assert response.attribution == ["RainViewer"]
    assert response.provider_id == "rainviewer"
    assert response.result_type == "raster"
    assert response.payload["renderingMode"] == "raster-tile"
    assert response.payload["tileUrl"] == "https://tiles.test/{z}/{x}/{y}.png"
    assert response.stale is False


###############################################################################
def test_rainviewer_provider_uses_stale_cache_when_refresh_fails() -> None:
    clock = _Clock()
    cache = GeospatialCache(clock=clock)
    cache.set(
        "rainviewer:latest-radar",
        {
            "tile_url_template": "https://stale.test/{z}/{x}/{y}.png",
            "latest_time": 100,
            "frame_count": 1,
            "attribution": "RainViewer",
        },
        ttl_seconds=1,
        stale_while_revalidate_seconds=10,
    )
    clock.value = 2.0
    provider = RainViewerProvider(
        service=_RainViewerService(fail=True),  # type: ignore[arg-type]
        cache=cache,
    )

    response = run_async_in_thread(
        provider.fetch(ProviderRequest(capability_id="rainviewer_precipitation_radar"))
    )

    assert response.stale is True
    assert response.payload["tileUrl"] == "https://stale.test/{z}/{x}/{y}.png"
    assert response.warnings


###############################################################################
def test_rainviewer_provider_reports_unavailable_without_cache() -> None:
    provider = RainViewerProvider(service=_RainViewerService(fail=True))  # type: ignore[arg-type]

    with pytest.raises(ProviderUnavailableError):
        run_async_in_thread(
            provider.fetch(
                ProviderRequest(capability_id="rainviewer_precipitation_radar")
            )
        )


###############################################################################
def test_rainviewer_provider_rejects_malformed_payload() -> None:
    provider = RainViewerProvider(
        service=_RainViewerService(payload={"latest_time": 123}),  # type: ignore[arg-type]
    )

    with pytest.raises(ProviderMalformedPayloadError, match="usable radar tile frame"):
        run_async_in_thread(
            provider.fetch(
                ProviderRequest(capability_id="rainviewer_precipitation_radar")
            )
        )


###############################################################################
def test_rainviewer_provider_uses_stale_cache_when_payload_is_malformed() -> None:
    clock = _Clock()
    cache = GeospatialCache(clock=clock)
    cache.set(
        "rainviewer:latest-radar",
        {
            "tile_url_template": "https://stale.test/{z}/{x}/{y}.png",
            "latest_time": 100,
            "frame_count": 1,
            "attribution": "RainViewer",
        },
        ttl_seconds=1,
        stale_while_revalidate_seconds=10,
    )
    clock.value = 2.0
    provider = RainViewerProvider(
        service=_RainViewerService(payload={"tile_url_template": ""}),  # type: ignore[arg-type]
        cache=cache,
    )

    response = run_async_in_thread(
        provider.fetch(ProviderRequest(capability_id="rainviewer_precipitation_radar"))
    )

    assert response.stale is True
    assert response.payload["tileUrl"] == "https://stale.test/{z}/{x}/{y}.png"


###############################################################################
def test_rainviewer_provider_caches_successful_metadata_for_five_minutes() -> None:
    service = _RainViewerService()
    provider = RainViewerProvider(service=service)  # type: ignore[arg-type]
    request = ProviderRequest(capability_id="rainviewer_precipitation_radar")

    first = run_async_in_thread(provider.fetch(request))
    second = run_async_in_thread(provider.fetch(request))

    assert first.payload == second.payload
    assert service.calls == 1


###############################################################################
def test_rainviewer_provider_handles_timeout_like_service_failure() -> None:

    ###############################################################################
    class _TimeoutService:
        # -------------------------------------------------------------------------
        async def get_latest_radar_metadata(self) -> dict[str, object]:
            raise RainViewerRequestError("timed out")

    provider = RainViewerProvider(service=_TimeoutService())  # type: ignore[arg-type]

    with pytest.raises(ProviderUnavailableError, match="timed out"):
        run_async_in_thread(
            provider.fetch(
                ProviderRequest(capability_id="rainviewer_precipitation_radar")
            )
        )


###############################################################################
def test_rainviewer_service_returns_cached_metadata_without_refetch() -> None:
    calls: list[str] = []

    async def _fetcher(
        url: str, headers: dict[str, str] | None = None
    ) -> dict[str, object]:
        calls.append(url)
        _ = headers
        return {
            "host": "https://tilecache.rainviewer.com",
            "radar": {
                "past": [
                    {"time": 100, "path": "/v2/radar/100"},
                    {"time": 200, "path": "/v2/radar/200"},
                ]
            },
        }

    service = RainViewerService(fetcher=_fetcher, cache_ttl_s=300.0)

    first = run_async_in_thread(service.get_latest_radar_metadata())
    second = run_async_in_thread(service.get_latest_radar_metadata())

    assert first["latest_time"] == 200
    assert (
        first["tile_url_template"]
        == "https://tilecache.rainviewer.com/v2/radar/200/256/{z}/{x}/{y}/2/1_1.png"
    )
    assert second["latest_time"] == 200
    assert calls == ["https://api.rainviewer.com/public/weather-maps.json"]


###############################################################################
def test_rainviewer_service_rejects_malformed_payload() -> None:
    async def _fetcher(
        url: str, headers: dict[str, str] | None = None
    ) -> dict[str, object]:
        _ = url, headers
        return {"host": "https://tilecache.rainviewer.com", "radar": {"past": []}}

    service = RainViewerService(fetcher=_fetcher)

    try:
        run_async_in_thread(service.get_latest_radar_metadata())
    except RainViewerRequestError as exc:
        assert "recent radar history frames" in str(exc)
    else:
        raise AssertionError("RainViewerRequestError was not raised.")


# --- test_geospatial_snapshot_prototypes.py ---


###############################################################################
def test_openchargemap_requires_key_for_hosted_access() -> None:
    try:
        run_async_in_thread(
            OpenChargeMapProvider().fetch(
                ProviderRequest(
                    capability_id="openchargemap_ev_charging",
                    params={"latitude": 41.9, "longitude": 12.5, "live": True},
                )
            )
        )
    except ProviderAuthError as exc:
        assert "Geospatial Access" in str(exc)
    else:
        raise AssertionError("Hosted Open Charge Map access must not be anonymous.")


###############################################################################
def test_openchargemap_reads_local_snapshot(tmp_path) -> None:
    snapshot = tmp_path / "ocm.json"
    snapshot.write_text(
        json.dumps(
            [
                {
                    "ID": 1,
                    "AddressInfo": {
                        "Title": "Charger",
                        "Latitude": 41.9,
                        "Longitude": 12.5,
                    },
                }
            ]
        ),
        encoding="utf-8",
    )
    response = run_async_in_thread(
        OpenChargeMapProvider(snapshot_path=snapshot).fetch(
            ProviderRequest(
                capability_id="openchargemap_ev_charging",
                params={"live": True, "latitude": 41.9, "longitude": 12.5},
            )
        )
    )
    assert response.payload["sourceMode"] == "local-snapshot"
    assert response.payload["featureCount"] == 1


###############################################################################
@pytest.mark.asyncio
async def test_weather_grid_carries_a_requested_hourly_variable_to_the_provider_and_features():
    seen: list[tuple[str, ...]] = []

    ###############################################################################
    class Service:
        weather_base_url = "https://api.open-meteo.com/v1/forecast"

        # -------------------------------------------------------------------------
        async def get_weather_grid(
            self, points, past_days, extra_variables=(), failure_reasons=None
        ):
            seen.append(extra_variables)
            row = {
                "elevation": 0,
                "current": {"time": "2026-10-20T12:00", "temperature_2m": 10},
                "hourly": {
                    "time": ["2026-10-20T11:00", "2026-10-20T12:00"],
                    "temperature_2m": [9, 10],
                    "precipitation": [0, 0],
                    "cloud_cover": [10, 30],
                },
                "hourly_units": {"cloud_cover": "%"},
            }
            return [row for _ in points]

    result = await OpenMeteoProvider(service=Service()).fetch(
        ProviderRequest(
            capability_id="openmeteo_weather_forecast",
            bbox=(5.95, 45.8, 10.5, 47.8),
            params={
                "sampling": "area",
                "mask_countries": ["CH"],
                "requested_attributes": ["cloud cover", "visibility"],
            },
        )
    )
    assert seen[0] == ("cloud_cover",)
    assert all(
        feature["cloud_cover_mean"] == 20 for feature in result.payload["features"]
    )
    assert result.units["cloud_cover_mean"] == "%"


###############################################################################
def test_rainviewer_discloses_a_requested_time_it_cannot_honour() -> None:
    provider = RainViewerProvider(service=_RainViewerService())  # type: ignore[arg-type]

    response = run_async_in_thread(
        provider.fetch(
            ProviderRequest(
                capability_id="rainviewer_precipitation_radar",
                time=datetime(2026, 12, 1, tzinfo=UTC),
                params={"temporal_mode": "historical"},
            )
        )
    )

    assert response.coverage is not None
    assert response.coverage["temporal_scope_satisfied"] is False
    assert any("not applied" in warning for warning in response.warnings)


###############################################################################
def test_eea_noise_is_valid_empty_outside_the_service_bounds() -> None:
    from server.services.geospatial.providers.eea import EEAProvider

    metadata = {"bounds": [-35, 24, 45, 72], "url": "https://eea.test/wms"}

    def fetch(**params: object):
        return run_async_in_thread(
            EEAProvider().fetch(
                ProviderRequest(
                    capability_id="eea_noise_end2022",
                    params={"metadata": metadata, **params},
                )
            )
        )

    assert fetch(latitude=48.85, longitude=2.35).result_status == "ok"
    tokyo = fetch(latitude=35.68, longitude=139.69)
    assert tokyo.result_status == "valid_empty"
    assert tokyo.coverage == {"spatial_scope_satisfied": False}
    assert tokyo.warnings


###############################################################################
def test_jrc_rejects_a_reversed_time_window_and_warns_outside_the_record() -> None:
    capability = "jrc_surface_water_change"
    from server.services.geospatial.providers.base import ProviderInvalidQueryError
    from server.services.geospatial.providers.jrc import JRCSurfaceWaterProvider

    provider = JRCSurfaceWaterProvider()
    with pytest.raises(ProviderInvalidQueryError):
        run_async_in_thread(
            provider.fetch(
                ProviderRequest(
                    capability_id=capability,
                    time=datetime(2020, 1, 1, tzinfo=UTC),
                    params={"end_time_iso": "2010-01-01T00:00:00Z"},
                )
            )
        )
    future = run_async_in_thread(
        provider.fetch(
            ProviderRequest(
                capability_id=capability, time=datetime(2030, 1, 1, tzinfo=UTC)
            )
        )
    )
    assert future.coverage is not None
    assert future.coverage["temporal_scope_satisfied"] is False
    assert future.warnings


###############################################################################
def test_worldcover_warns_when_asked_for_another_year() -> None:
    from server.services.geospatial.providers.esa import ESAProvider

    response = run_async_in_thread(
        ESAProvider().fetch(
            ProviderRequest(
                capability_id="esa_worldcover",
                time=datetime(2030, 1, 1, tzinfo=UTC),
                params={"metadata": {"source_protocol": "WMS"}},
            )
        )
    )
    assert response.coverage == {"temporal_scope_satisfied": False}
    assert response.warnings

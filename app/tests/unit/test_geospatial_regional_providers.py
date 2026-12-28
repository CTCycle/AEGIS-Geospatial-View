from __future__ import annotations

from typing import Any
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from tests.conftest import run_async_in_thread
import json
from urllib.parse import parse_qs, urlsplit

import pytest
import asyncio
from server.services.geospatial.providers.base import (
    ProviderAuthError,
    ProviderInvalidQueryError,
    ProviderLocationRequiredError,
    ProviderTimeoutError,
    ProviderMalformedPayloadError,
    ProviderRequest,
    ProviderResponse,
    ProviderUnavailableError,
)
from server.services.geospatial.providers.fema import FEMA_NFHL_EXPORT_URL, FEMAProvider
from server.services.geospatial.providers.nasa_firms import NASAFIRMSProvider
from server.services.geospatial.providers.noaa import NOAAProvider
from server.services.geospatial.providers.usgs import USGSProvider
from server.services.geospatial.providers import http as provider_http
from server.services.geospatial.providers.emsc import EMSC_FDSN_URL, EMSCProvider
from server.services.geospatial.providers.gdacs import GDACS_EVENTS_URL, GDACSProvider
from server.services.geospatial.providers.geoboundaries import (
    GITHUB_MEDIA_PREFIX,
    GeoBoundariesProvider,
    media_url,
)
from server.services.catalog.loader import country_iso3
from server.services.geospatial.providers.jrc import JRCSurfaceWaterProvider
from server.services.geospatial.cache import GeospatialCache
from server.services.geospatial.providers.eea import EEAProvider
from server.services.geospatial.providers.esa import ESAProvider
from server.services.geospatial.providers.eurostat import EurostatProvider
from server.services.geospatial.manifest_loader import GeospatialManifestLoader
from server.services.geospatial.provider_registry import ProviderRegistry
from server.services.geospatial.providers.openmeteo import OpenMeteoProvider
from server.services.geospatial.providers.soilgrids import SoilGridsProvider
from server.services.geospatial.runtime_registry import RuntimeRegistry

# --- test_hazard_provider_adapters.py ---


###############################################################################
def test_usgs_provider_builds_earthquake_and_water_urls() -> None:
    earthquake = run_async_in_thread(
        USGSProvider().fetch(ProviderRequest(capability_id="usgs_earthquakes"))
    )
    water = run_async_in_thread(
        USGSProvider().fetch(
            ProviderRequest(
                capability_id="usgs_water_gauges",
                bbox=(-78.0, 38.0, -77.0, 39.0),
            )
        )
    )

    assert earthquake.payload["renderingMode"] == "clustered-points"
    assert "earthquake.usgs.gov" in earthquake.payload["featuresUrl"]
    assert earthquake.payload["legend"]["type"]
    assert (
        "api.waterdata.usgs.gov/ogcapi/v0/collections/latest-continuous/items"
        in water.payload["featuresUrl"]
    )
    assert "bbox=-78.0%2C38.0%2C-77.0%2C39.0" in water.payload["featuresUrl"]
    assert water.payload["freshnessLabel"]


###############################################################################
def test_usgs_provider_normalizes_live_earthquake_geojson() -> None:
    async def fetcher(url: str, headers=None):  # noqa: ANN001
        assert "all_day.geojson" in url
        return {
            "type": "FeatureCollection",
            "features": [
                {
                    "id": "quake-1",
                    "properties": {
                        "place": "10 km S of Test",
                        "mag": 2.5,
                        "time": 1778486400000,
                        "url": "https://earthquake.usgs.gov/quake-1",
                    },
                    "geometry": {"type": "Point", "coordinates": [-122.1, 38.2, 5.0]},
                }
            ],
        }

    response = run_async_in_thread(
        USGSProvider(fetcher=fetcher).fetch(
            ProviderRequest(capability_id="usgs_earthquakes", params={"live": True})
        )
    )

    assert response.payload["totalResults"] == 1
    assert response.payload["features"][0]["category"] == "earthquake"
    assert response.payload["features"][0]["magnitude"] == 2.5
    # Depth is a record field, so "the deepest" can be ranked and filtered.
    assert response.payload["features"][0]["depth_km"] == 5.0
    # Clock time, not Unix milliseconds the model would have to convert.
    assert response.payload["features"][0]["time"] == "2026-05-11T08:00:00Z"


###############################################################################
def test_usgs_dated_range_queries_catalog_with_bbox_and_reports_scope() -> None:
    urls: list[str] = []

    async def fetcher(url: str, headers=None):  # noqa: ANN001
        _ = headers
        urls.append(url)
        return {
            "type": "FeatureCollection",
            "features": [
                {
                    "id": "march-1",
                    "properties": {"place": "Japan", "mag": 5.1, "time": 1710000000000},
                    "geometry": {"type": "Point", "coordinates": [140.0, 36.0, 10.0]},
                }
            ],
        }

    response = run_async_in_thread(
        USGSProvider(fetcher=fetcher).fetch(
            ProviderRequest(
                capability_id="usgs_earthquakes",
                bbox=(129.0, 31.0, 146.0, 46.0),
                time=datetime(2024, 3, 1, tzinfo=UTC),
                params={"live": True, "end_time_iso": "2024-03-31T00:00:00Z"},
            )
        )
    )

    assert "fdsnws/event/1/query" in urls[0]
    assert "starttime=2024-03-01T00%3A00%3A00" in urls[0]
    assert "endtime=2024-03-31T00%3A00%3A00" in urls[0]
    assert "minlongitude=129.0" in urls[0]
    assert response.payload["timeMode"] == "historical"
    assert response.payload["totalResults"] == 1
    assert response.coverage["temporal_scope_satisfied"] is True
    assert response.coverage["bbox"] == [129.0, 31.0, 146.0, 46.0]
    assert response.coverage["truncated"] is False
    assert "M4.5" in response.coverage["completeness_note"]
    assert response.observation_time == "2024-03-09T16:00:00Z"


###############################################################################
def test_usgs_dated_range_empty_is_valid_empty_and_bad_ranges_are_rejected() -> None:
    async def fetcher(url: str, headers=None):  # noqa: ANN001
        _ = url, headers
        return {"type": "FeatureCollection", "features": []}

    start = datetime(2024, 3, 1, tzinfo=UTC)
    empty = run_async_in_thread(
        USGSProvider(fetcher=fetcher).fetch(
            ProviderRequest(
                capability_id="usgs_earthquakes",
                time=start,
                params={"live": True, "end_time_iso": "2024-03-05T00:00:00Z"},
            )
        )
    )
    assert empty.result_status == "valid_empty"

    for end in ("2024-02-01T00:00:00Z", "2026-03-01T00:00:00Z"):
        with pytest.raises(ProviderInvalidQueryError):
            run_async_in_thread(
                USGSProvider(fetcher=fetcher).fetch(
                    ProviderRequest(
                        capability_id="usgs_earthquakes",
                        time=start,
                        params={"live": True, "end_time_iso": end},
                    )
                )
            )


###############################################################################
def test_usgs_bbox_filter_preserves_antimeridian_scope() -> None:
    async def fetcher(url: str, headers=None):  # noqa: ANN001
        _ = url, headers
        return {
            "type": "FeatureCollection",
            "features": [
                {
                    "id": "east-edge",
                    "properties": {"place": "east", "mag": 1.0},
                    "geometry": {"type": "Point", "coordinates": [179.5, 0.0]},
                },
                {
                    "id": "west-edge",
                    "properties": {"place": "west", "mag": 1.0},
                    "geometry": {"type": "Point", "coordinates": [-179.5, 0.0]},
                },
                {
                    "id": "middle",
                    "properties": {"place": "middle", "mag": 1.0},
                    "geometry": {"type": "Point", "coordinates": [0.0, 0.0]},
                },
            ],
        }

    response = run_async_in_thread(
        USGSProvider(fetcher=fetcher).fetch(
            ProviderRequest(
                capability_id="usgs_earthquakes",
                bbox=(170.0, -10.0, -170.0, 10.0),
                params={"live": True},
            )
        )
    )

    assert [item["id"] for item in response.payload["features"]] == [
        "east-edge",
        "west-edge",
    ]


###############################################################################
def test_usgs_provider_normalizes_live_water_gauges() -> None:
    def series(code: str, value: str, unit: str) -> dict[str, Any]:
        return {
            "id": f"series-{code}",
            "geometry": {"type": "Point", "coordinates": [-77.127, 38.949]},
            "properties": {
                "monitoring_location_id": "USGS-01646500",
                "parameter_code": code,
                "value": value,
                "time": "2026-05-11T12:00:00Z",
                "unit_of_measure": unit,
            },
        }

    async def fetcher(url: str, headers=None):  # noqa: ANN001
        if "/monitoring-locations/items" in url:
            assert "USGS-01646500" in url
            return {
                "features": [
                    {
                        "id": "USGS-01646500",
                        "properties": {"monitoring_location_name": "POTOMAC RIVER"},
                    }
                ]
            }
        assert "/latest-continuous/items" in url and "00060%2C00065" in url
        # Retired gauges keep their last reading for years.
        assert "time=P7D" in url
        return {
            "type": "FeatureCollection",
            "features": [
                series("00065", "4.1", "ft"),
                series("00060", "9870", "ft^3/s"),
            ],
        }

    response = run_async_in_thread(
        USGSProvider(fetcher=fetcher).fetch(
            ProviderRequest(
                capability_id="usgs_water_gauges",
                bbox=(-78.0, 38.0, -77.0, 39.0),
                params={"live": True},
            )
        )
    )

    assert response.payload["totalResults"] == 1
    gauge = response.payload["features"][0]
    assert (gauge["id"], gauge["name"]) == ("USGS-01646500", "POTOMAC RIVER")
    assert (gauge["gauge_height_ft"], gauge["streamflow_ft3_s"]) == (4.1, 9870.0)


###############################################################################
def test_noaa_provider_builds_alert_radar_and_coops_descriptors() -> None:
    alerts = run_async_in_thread(
        NOAAProvider().fetch(ProviderRequest(capability_id="noaa_weather_alerts"))
    )
    radar = run_async_in_thread(
        NOAAProvider().fetch(ProviderRequest(capability_id="noaa_radar"))
    )
    coops = run_async_in_thread(
        NOAAProvider().fetch(ProviderRequest(capability_id="noaa_coops_water_levels"))
    )

    assert alerts.payload["renderingMode"] == "geojson"
    assert alerts.payload["legend"]["label"]
    assert radar.payload["renderingMode"] == "raster-tile"
    assert radar.payload["legend"]["label"]
    assert coops.payload["status"] == "server-side-only"
    assert "featuresUrl" not in coops.payload
    assert coops.payload["freshnessLabel"]


###############################################################################
def test_noaa_provider_normalizes_live_alert_geojson() -> None:
    async def fetcher(url: str, headers=None):  # noqa: ANN001
        assert "api.weather.gov/alerts/active" in url
        assert headers and "User-Agent" in headers
        return {
            "type": "FeatureCollection",
            "features": [
                {
                    "id": "alert-1",
                    "properties": {
                        "event": "Flood Warning",
                        "severity": "Severe",
                        "certainty": "Likely",
                        "urgency": "Expected",
                        "areaDesc": "Test County",
                        "effective": "2026-05-11T12:00:00Z",
                        "expires": "2026-05-11T18:00:00Z",
                        "senderName": "NWS Test",
                    },
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [[[-77.0, 38.0], [-76.9, 38.0], [-77.0, 38.0]]],
                    },
                }
            ],
        }

    response = run_async_in_thread(
        NOAAProvider(fetcher=fetcher).fetch(
            ProviderRequest(
                capability_id="noaa_weather_alerts",
                bbox=(-78.0, 38.0, -77.0, 39.0),
                params={"live": True},
            )
        )
    )

    assert response.payload["totalResults"] == 1
    assert response.payload["features"][0]["category"] == "weather_alert"
    assert response.payload["features"][0]["severity"] == "Severe"


###############################################################################
def test_noaa_provider_resolves_missing_alert_geometry_from_affected_zones() -> None:
    calls: list[str] = []
    zone_urls = [
        "https://api.weather.gov/zones/forecast/TXZ213",
        "https://api.weather.gov/zones/forecast/TXZ237",
    ]

    async def fetcher(url: str, headers=None):  # noqa: ANN001
        calls.append(url)
        assert headers and "User-Agent" in headers
        if "api.weather.gov/alerts/active" in url:
            return {
                "type": "FeatureCollection",
                "features": [
                    {
                        "id": "alert-air-quality",
                        "properties": {
                            "event": "Air Quality Alert",
                            "areaDesc": "Houston area",
                            "affectedZones": [
                                *zone_urls,
                                "https://attacker.example/zones/forecast/NOPE",
                            ],
                            "geocode": {"UGC": ["TXZ213", "TXZ237", "BAD"]},
                        },
                        "geometry": None,
                    }
                ],
            }
        assert url in zone_urls
        return {
            "type": "Feature",
            "geometry": {
                "type": "Polygon",
                "coordinates": [
                    [
                        [-95.6, 29.5],
                        [-95.3, 29.5],
                        [-95.3, 29.9],
                        [-95.6, 29.9],
                        [-95.6, 29.5],
                    ]
                ],
            },
        }

    response = run_async_in_thread(
        NOAAProvider(fetcher=fetcher).fetch(
            ProviderRequest(
                capability_id="noaa_weather_alerts",
                bbox=(-96.0, 29.0, -95.0, 30.0),
                params={"live": True},
            )
        )
    )

    assert calls[0].startswith("https://api.weather.gov/alerts/active")
    assert sorted(call for call in calls if "/zones/" in call) == zone_urls
    feature = response.payload["features"][0]
    assert feature["geometry"]["type"] == "GeometryCollection"
    assert len(feature["geometry"]["geometries"]) == 2
    assert feature["metadata"]["geometrySource"] == "affected_zones"
    assert response.result_status == "ok"
    assert response.partial is False
    assert response.warnings == []


###############################################################################
def test_noaa_provider_loads_many_zone_outlines_together() -> None:
    calls: list[str] = []
    land = [f"https://api.weather.gov/zones/forecast/CAZ{i:03d}" for i in range(1, 13)]
    marine = "https://api.weather.gov/zones/forecast/PZZ530"
    square = {
        "type": "Polygon",
        "coordinates": [[[-120, 36], [-119, 36], [-119, 37], [-120, 37], [-120, 36]]],
    }

    def zone(field: str, zone_id: str) -> dict[str, object]:
        return {"type": "Feature", "properties": {field: zone_id}, "geometry": square}

    async def fetcher(url: str, headers=None):  # noqa: ANN001
        calls.append(url)
        if "alerts/active" in url:
            return {
                "type": "FeatureCollection",
                "features": [
                    {
                        "id": "many-zones",
                        "properties": {
                            "event": "Heat Advisory",
                            "affectedZones": [*land, marine],
                        },
                        "geometry": None,
                    }
                ],
            }
        if "MapServer/8/" in url:
            # CA012 is missing from the answer and must be asked for on its own.
            return {
                "features": [zone("state_zone", f"CA{i:03d}") for i in range(1, 12)]
            }
        if "MapServer/5/" in url:
            return {"features": [zone("id", "PZZ530")]}
        return {"type": "Feature", "geometry": square}

    response = run_async_in_thread(
        NOAAProvider(fetcher=fetcher).fetch(
            ProviderRequest(
                capability_id="noaa_weather_alerts",
                bbox=(-120.0, 36.0, -119.5, 36.5),
                params={"live": True},
            )
        )
    )

    assert sum("MapServer" in call for call in calls) == 2
    assert sorted(call for call in calls if "/zones/" in call) == [land[-1]]
    assert len(response.payload["features"][0]["geometry"]["geometries"]) == 13
    assert response.partial is False


###############################################################################
def test_noaa_provider_keeps_alert_data_when_zone_geometry_is_temporarily_unavailable() -> (
    None
):
    async def fetcher(url: str, headers=None):  # noqa: ANN001
        if "api.weather.gov/alerts/active" in url:
            return {
                "type": "FeatureCollection",
                "features": [
                    {
                        "id": "alert-zone-failure",
                        "properties": {
                            "event": "Air Quality Alert",
                            "affectedZones": [
                                "https://api.weather.gov/zones/forecast/TXZ213"
                            ],
                        },
                        "geometry": None,
                    }
                ],
            }
        raise ProviderUnavailableError("zone service unavailable")

    response = run_async_in_thread(
        NOAAProvider(fetcher=fetcher).fetch(
            ProviderRequest(
                capability_id="noaa_weather_alerts",
                params={"live": True},
            )
        )
    )

    assert response.result_status == "partial"
    assert response.partial is True
    assert response.payload["features"][0]["geometry"] is None
    assert response.payload["features"][0]["metadata"]["geometrySource"] == "unresolved"
    assert any("zone" in warning.casefold() for warning in response.warnings)


###############################################################################
def test_fema_provider_builds_nfhl_tile_descriptor() -> None:
    response = run_async_in_thread(
        FEMAProvider().fetch(ProviderRequest(capability_id="fema_nfhl_flood_zones"))
    )

    assert response.result_status == "ok"
    assert response.result_type == "raster"
    assert response.payload["renderingMode"] == "raster-tile"
    assert response.payload["tileUrl"] == FEMA_NFHL_EXPORT_URL
    assert (
        "/arcgis/rest/services/public/NFHL/MapServer/export"
        in response.payload["tileUrl"]
    )
    assert "layers=show:28" in response.payload["tileUrl"]
    assert response.payload["layer"] == "28"
    assert response.payload["legend"]["type"]


###############################################################################
def test_nasa_firms_requires_key_before_descriptor() -> None:
    with pytest.raises(ProviderAuthError):
        run_async_in_thread(
            NASAFIRMSProvider().fetch(
                ProviderRequest(
                    capability_id="nasa_firms_active_fires",
                    bbox=(-123.0, 38.0, -121.0, 40.0),
                )
            )
        )

    response = run_async_in_thread(
        NASAFIRMSProvider(api_key="test-key").fetch(
            ProviderRequest(
                capability_id="nasa_firms_active_fires",
                bbox=(-123.0, 38.0, -121.0, 40.0),
            )
        )
    )
    assert response.payload["status"] == "server-side-only"
    assert "test-key" not in str(response.payload)
    assert response.payload["freshnessLabel"]


###############################################################################
def _firms_fetcher(rows: dict[str, str], *, ended: str = "") -> Callable[[str], str]:
    """FIRMS answering with ``rows`` per feed, one feed having ended long ago."""

    today = datetime.now(UTC).date().isoformat()

    def fetcher(url: str) -> str:
        assert "test-key" in url
        if "data_availability" in url:
            return "data_id,min_date,max_date\nMODIS_NRT,2026-01-01,9999-01-01\n" + (
                "".join(
                    f"{feed},2020-01-01,{'2020-02-01' if feed == ended else today}\n"
                    for feed in rows
                )
            )
        feed = next(feed for feed in rows if f"/{feed}/" in url)
        assert feed != ended
        return rows[feed]

    return fetcher


FIRMS_HEADER = "latitude,longitude,bright_ti4,confidence,acq_date,acq_time,frp\n"


###############################################################################
def _fetch_fires(fetcher: Callable[[str], str]) -> ProviderResponse:
    return run_async_in_thread(
        NASAFIRMSProvider(api_key="test-key", fetcher=fetcher).fetch(
            ProviderRequest(
                capability_id="nasa_firms_active_fires",
                bbox=(-123.0, 38.0, -121.0, 40.0),
                params={"live": True},
            )
        )
    )


###############################################################################
def test_nasa_firms_merges_publishing_satellites_over_the_last_day() -> None:
    now = datetime.now(UTC)
    recent = (now - timedelta(hours=20)).strftime("%Y-%m-%d,%H%M")
    old = (now - timedelta(hours=30)).strftime("%Y-%m-%d,%H%M")

    response = _fetch_fires(
        _firms_fetcher(
            {
                "VIIRS_SNPP_NRT": "",
                "VIIRS_NOAA20_NRT": f"{FIRMS_HEADER}38.2,-122.1,345.6,h,{recent},12.4\n",
                "VIIRS_NOAA21_NRT": f"{FIRMS_HEADER}38.3,-122.2,340.0,n,{recent},3.0\n"
                f"38.4,-122.3,340.0,n,{old},9.0\n",
            },
            ended="VIIRS_SNPP_NRT",
        )
    )

    assert response.result_status == "ok"
    assert [item["latitude"] for item in response.payload["features"]] == [38.2, 38.3]
    assert response.payload["features"][0]["category"] == "active_fire"
    assert response.payload["features"][0]["timestamp"] == (
        now - timedelta(hours=20)
    ).strftime("%Y-%m-%dT%H:%M:00Z")
    assert response.coverage is not None
    assert response.coverage["feeds"] == ["VIIRS_NOAA20_NRT", "VIIRS_NOAA21_NRT"]


###############################################################################
def test_nasa_firms_reports_no_fires_only_from_a_publishing_satellite() -> None:
    assert (
        _fetch_fires(_firms_fetcher({"VIIRS_NOAA20_NRT": FIRMS_HEADER})).result_status
        == "valid_empty"
    )
    with pytest.raises(ProviderUnavailableError):
        _fetch_fires(
            _firms_fetcher({"VIIRS_SNPP_NRT": FIRMS_HEADER}, ended="VIIRS_SNPP_NRT")
        )
    for body in ("", "<html>maintenance</html>", '{"error": "x"}'):
        with pytest.raises(ProviderMalformedPayloadError):
            _fetch_fires(_firms_fetcher({"VIIRS_NOAA20_NRT": body}))


###############################################################################
@pytest.mark.asyncio
async def test_usgs_magnitude_filter_feed_and_dated_query():
    urls = []

    async def fetcher(url, headers=None):
        urls.append(url)
        return {
            "type": "FeatureCollection",
            "features": [
                {
                    "id": str(mag),
                    "properties": {"mag": mag},
                    "geometry": {"type": "Point", "coordinates": [8, 45]},
                }
                for mag in [1, 3, 5]
            ],
        }

    provider = USGSProvider(fetcher=fetcher)
    feed = await provider.fetch(
        ProviderRequest(
            capability_id="usgs_earthquakes",
            params={"live": True, "filters": {"min_magnitude": 2.5}},
        )
    )
    assert [item["magnitude"] for item in feed.payload["features"]] == [3, 5]
    assert feed.coverage["min_magnitude"] == 2.5
    await provider.fetch(
        ProviderRequest(
            capability_id="usgs_earthquakes",
            time=datetime(2026, 10, 19, tzinfo=UTC),
            params={
                "live": True,
                "end_time_iso": "2026-10-20T00:00:00Z",
                "filters": {"min_magnitude": 2.5},
            },
        )
    )
    assert "minmagnitude=2.5" in urls[-1]


###############################################################################
@pytest.mark.asyncio
async def test_usgs_ranked_query_orders_by_magnitude_and_reports_applied_filters():
    urls = []

    async def fetcher(url, headers=None):
        urls.append(url)
        return {"type": "FeatureCollection", "features": []}

    response = await USGSProvider(fetcher=fetcher).fetch(
        ProviderRequest(
            capability_id="usgs_earthquakes",
            time=datetime(2026, 11, 29, tzinfo=UTC),
            params={
                "live": True,
                "end_time_iso": "2026-12-06T00:00:00Z",
                "order_by": "magnitude",
                "filters": {"min_magnitude": 4.5, "max_depth_km": 30},
            },
        )
    )

    assert "orderby=magnitude" in urls[-1]
    assert response.applied_filters == ["min_magnitude"]


###############################################################################
@pytest.mark.asyncio
async def test_usgs_honours_magnitude_min_alias():
    async def fetcher(url, headers=None):
        return {
            "type": "FeatureCollection",
            "features": [
                {
                    "id": str(mag),
                    "properties": {"mag": mag},
                    "geometry": {"type": "Point", "coordinates": [8, 45]},
                }
                for mag in [1, 3, 5]
            ],
        }

    feed = await USGSProvider(fetcher=fetcher).fetch(
        ProviderRequest(
            capability_id="usgs_earthquakes",
            params={"live": True, "filters": {"magnitude_min": 5}},
        )
    )
    assert [item["magnitude"] for item in feed.payload["features"]] == [5]
    assert feed.coverage["min_magnitude"] == 5


###############################################################################
@pytest.mark.asyncio
async def test_emsc_queries_seismicportal_and_normalizes_events():
    urls = []

    async def fetcher(url, headers=None):
        urls.append(url)
        return {
            "type": "FeatureCollection",
            "features": [
                {
                    "id": "20261020_0000162",
                    "properties": {
                        "unid": "20261020_0000162",
                        "time": "2026-10-20T11:54:53.055513Z",
                        "flynn_region": "FRANCE",
                        "lat": 45.5955,
                        "lon": 3.9241,
                        "depth": 0.0,
                        "mag": 2.1,
                        "magtype": "ml",
                        "auth": "ReNaSS",
                    },
                }
            ],
        }

    response = await EMSCProvider(fetcher=fetcher).fetch(
        ProviderRequest(
            capability_id="emsc_earthquakes",
            bbox=(-25.0, 34.0, 45.0, 72.0),
            params={"live": True, "filters": {"min_magnitude": 2}},
        )
    )
    assert urls[0].startswith(EMSC_FDSN_URL) and "format=json" in urls[0]
    assert (
        "minmagnitude=2.0" in urls[0]
        and "minlatitude=34.0" in urls[0]
        and "starttime=" in urls[0]
    )
    [event] = response.payload["features"]
    assert (
        event["name"] == "France"
        and event["magnitude"] == 2.1
        and event["time"] == "2026-10-20T11:54:53Z"
        and event["depth_km"] == 0.0
    )
    assert response.attribution == ["EMSC-CSEM SeismicPortal"]
    assert "M2.5-3" in response.coverage["completeness_note"]


###############################################################################
@pytest.mark.asyncio
async def test_emsc_empty_204_body_is_valid_empty(monkeypatch):
    async def empty_body(url, headers=None):
        return b""

    monkeypatch.setattr(provider_http, "fetch_bytes_url", empty_body)
    response = await EMSCProvider().fetch(
        ProviderRequest(
            capability_id="emsc_earthquakes",
            bbox=(-25.0, 34.0, 45.0, 72.0),
            params={"live": True},
        )
    )
    assert response.result_status == "valid_empty"


###############################################################################
@pytest.mark.asyncio
async def test_macro_region_keeps_member_and_nearby_offshore_events_only():
    events = {
        "anatolia": (39.5, 28.5),
        "aegean_off_greece": (38.6, 24.3),
        "athens": (37.98, 23.73),
    }

    async def fetcher(url, headers=None):
        return {
            "type": "FeatureCollection",
            "features": [
                {
                    "properties": {
                        "unid": name,
                        "time": "2026-10-20T11:54:53Z",
                        "lat": lat,
                        "lon": lon,
                        "mag": 3.0,
                    }
                }
                for name, (lat, lon) in events.items()
            ],
        }

    response = await EMSCProvider(fetcher=fetcher).fetch(
        ProviderRequest(
            capability_id="emsc_earthquakes",
            bbox=(-25.0, 34.0, 45.0, 72.0),
            params={"live": True, "macro_region": "Europe"},
        )
    )
    assert {event["id"] for event in response.payload["features"]} == {
        "aegean_off_greece",
        "athens",
    }
    assert response.coverage["excluded_outside_region_events"] == 1


# --- test_regional_provider_adapters.py ---


###############################################################################
def test_eea_provider_returns_wms_descriptor() -> None:
    response = run_async_in_thread(
        EEAProvider().fetch(
            ProviderRequest(
                capability_id="eea_noise_end2022",
                params={
                    "metadata": {
                        "url": "https://example.test/wms",
                        "layers": "0,17,34,51",
                        "wms_version": "1.1.1",
                        "wms_exceptions": "application/vnd.ogc.se_xml",
                        "attribution": "EEA",
                    }
                },
            )
        )
    )

    assert response.payload["renderingMode"] == "wms"
    assert response.payload["serviceUrl"] == "https://example.test/wms"
    assert response.payload["layers"] == ["0,17,34,51"]
    assert response.payload["version"] == "1.1.1"
    assert response.payload["exceptions"] == "application/vnd.ogc.se_xml"
    assert response.payload["freshnessLabel"] == (
        "END-2022 reporting vintage; service updated 2025"
    )
    assert response.result_type == "raster"
    assert response.attribution == ["EEA"]


###############################################################################
def test_eea_provider_live_validation_uses_stale_cache_after_failure() -> None:
    clock = 0.0

    def now() -> float:
        return clock

    async def ok_fetcher(url: str, headers: dict[str, str] | None = None):
        return {"service": "WMS", "layers": ["0"]}

    provider = EEAProvider(
        fetcher=ok_fetcher,
        cache=GeospatialCache(clock=now),
        cache_ttl_seconds=1,
        stale_while_revalidate_seconds=10,
    )
    request = ProviderRequest(
        capability_id="eea_noise_end2022",
        params={"live_validate": True, "metadata": {"url": "https://example.test/wms"}},
    )
    first = run_async_in_thread(provider.fetch(request))

    async def failing_fetcher(url: str, headers: dict[str, str] | None = None):
        raise ProviderUnavailableError("timeout")

    clock = 2.0
    provider.fetcher = failing_fetcher
    stale = run_async_in_thread(provider.fetch(request))

    assert first.payload["liveValidation"]["service"] == "WMS"
    assert stale.stale is True
    assert stale.payload["liveValidation"]["layers"] == ["0"]
    assert stale.warnings


###############################################################################
def test_eea_provider_rejects_malformed_live_validation_without_cache() -> None:
    async def malformed_fetcher(url: str, headers: dict[str, str] | None = None):
        return ["not", "metadata"]

    with pytest.raises(ProviderUnavailableError):
        run_async_in_thread(
            EEAProvider(fetcher=malformed_fetcher).fetch(
                ProviderRequest(
                    capability_id="eea_noise_end2022",
                    params={
                        "live_validate": True,
                        "metadata": {"url": "https://example.test/wms"},
                    },
                )
            )
        )


###############################################################################
def test_esa_provider_returns_wms_descriptor_with_metadata() -> None:
    response = run_async_in_thread(
        ESAProvider().fetch(
            ProviderRequest(
                capability_id="esa_worldcover",
                params={
                    "metadata": {
                        "url": "https://example.test/wms",
                        "layer_id": "esa-worldcover-map-10m-2021-v2_map",
                        "source_protocol": "WMS",
                        "crs": "EPSG:3857",
                        "format": "image/png",
                        "wms_version": "1.3.0",
                        "wms_exceptions": "application/vnd.ogc.se_inimage",
                        "attribution": "ESA",
                    }
                },
            )
        )
    )

    assert response.payload["renderingMode"] == "wms"
    assert response.payload["layerId"] == "esa-worldcover-map-10m-2021-v2_map"
    assert response.payload["layers"] == "esa-worldcover-map-10m-2021-v2_map"
    assert response.payload["serviceUrl"] == "https://example.test/wms"
    assert response.payload["crs"] == "EPSG:3857"
    assert response.payload["format"] == "image/png"
    assert response.payload["version"] == "1.3.0"
    assert response.payload["exceptions"] == "application/vnd.ogc.se_inimage"
    assert response.payload["legend"]["source"] == "ESA WorldCover / Terrascope"
    assert response.payload["freshnessLabel"] == "WorldCover 2021 static source layer"
    assert response.result_type == "raster"
    assert response.attribution == ["ESA"]


###############################################################################
def test_esa_provider_preserves_wmts_descriptor_compatibility() -> None:
    response = run_async_in_thread(
        ESAProvider().fetch(
            ProviderRequest(
                capability_id="esa_worldcover",
                params={
                    "metadata": {
                        "url": "https://example.test/wmts",
                        "source_protocol": "WMTS",
                        "layer_id": "WORLDCOVER_2021_MAP",
                        "tile_matrix_set": "EPSG:3857",
                        "wmts_format": "image/png",
                        "wmts_style": "default",
                    }
                },
            )
        )
    )

    assert response.payload["renderingMode"] == "wmts"
    assert response.payload["serviceUrl"] == "https://example.test/wmts"
    assert response.payload["layerId"] == "WORLDCOVER_2021_MAP"
    assert response.payload["tileMatrixSet"] == "EPSG:3857"
    assert response.payload["format"] == "image/png"
    assert response.payload["style"] == "default"
    assert response.payload["legend"]["source"] == "ESA WorldCover / Terrascope"


###############################################################################
def test_esa_provider_live_validation_handles_timeout_and_stale_cache() -> None:
    clock = 0.0

    def now() -> float:
        return clock

    async def ok_fetcher(url: str, headers: dict[str, str] | None = None):
        return {"service": "WMS", "layers": ["esa-worldcover-map-10m-2021-v2_map"]}

    provider = ESAProvider(
        fetcher=ok_fetcher,
        cache=GeospatialCache(clock=now),
        cache_ttl_seconds=1,
        stale_while_revalidate_seconds=10,
    )
    request = ProviderRequest(
        capability_id="esa_worldcover",
        params={
            "live_validate": True,
            "metadata": {
                "url": "https://example.test/wms",
                "source_protocol": "WMS",
                "layer_id": "esa-worldcover-map-10m-2021-v2_map",
            },
        },
    )
    run_async_in_thread(provider.fetch(request))

    async def timeout_fetcher(url: str, headers: dict[str, str] | None = None):
        raise TimeoutError("timed out")

    clock = 2.0
    provider.fetcher = timeout_fetcher
    stale = run_async_in_thread(provider.fetch(request))

    assert stale.stale is True
    assert stale.payload["liveValidation"]["service"] == "WMS"


###############################################################################
def test_eurostat_provider_keeps_statistics_metadata_only_until_joined() -> None:
    response = run_async_in_thread(
        EurostatProvider().fetch(
            ProviderRequest(
                capability_id="eurostat_regional_demographics",
                params={"metadata": {"url": "https://example.test/jsonstat"}},
            )
        )
    )

    assert response.payload["renderingMode"] == "metadata-only"
    assert response.result_type == "metadata"
    assert response.payload["joinRequired"] is True
    assert response.payload["joinKey"] == "NUTS_ID"


###############################################################################
def test_eurostat_provider_validates_jsonstat_metadata_and_stale_cache() -> None:
    clock = 0.0

    def now() -> float:
        return clock

    async def ok_fetcher(url: str, headers: dict[str, str] | None = None):
        return {
            "label": "Population density",
            "id": ["geo", "time"],
            "size": [1, 1],
            "dimension": {"geo": {}, "time": {}},
            "updated": "2026-01-01",
        }

    provider = EurostatProvider(
        fetcher=ok_fetcher,
        cache=GeospatialCache(clock=now),
        cache_ttl_seconds=1,
        stale_while_revalidate_seconds=10,
    )
    request = ProviderRequest(
        capability_id="eurostat_regional_demographics",
        params={
            "live_validate": True,
            "metadata": {"url": "https://example.test/jsonstat"},
        },
    )
    first = run_async_in_thread(provider.fetch(request))

    async def malformed_fetcher(url: str, headers: dict[str, str] | None = None):
        return {"value": []}

    clock = 2.0
    provider.fetcher = malformed_fetcher
    stale = run_async_in_thread(provider.fetch(request))

    assert first.payload["jsonStatMetadata"]["dimensions"] == ["geo", "time"]
    assert stale.stale is True
    assert stale.payload["jsonStatMetadata"]["label"] == "Population density"


###############################################################################
def test_eurostat_provider_rejects_malformed_jsonstat_without_cache() -> None:
    async def malformed_fetcher(url: str, headers: dict[str, str] | None = None):
        return {"value": []}

    with pytest.raises(ProviderUnavailableError):
        run_async_in_thread(
            EurostatProvider(fetcher=malformed_fetcher).fetch(
                ProviderRequest(
                    capability_id="eurostat_regional_demographics",
                    params={
                        "live_validate": True,
                        "metadata": {"url": "https://example.test/jsonstat"},
                    },
                )
            )
        )


###############################################################################
def test_eurostat_provider_builds_fixture_backed_choropleth_payload() -> None:
    response = run_async_in_thread(
        EurostatProvider().fetch(
            ProviderRequest(
                capability_id="eurostat_regional_demographics",
                params={
                    "metric": "population_density",
                    "vintage": "2024",
                    "margin_of_error": 1.5,
                    "joined_features": [
                        {
                            "type": "Feature",
                            "properties": {"NUTS_ID": "IT", "value": 201.2},
                            "geometry": {
                                "type": "Polygon",
                                "coordinates": [
                                    [
                                        [12.0, 41.0],
                                        [13.0, 41.0],
                                        [13.0, 42.0],
                                        [12.0, 41.0],
                                    ]
                                ],
                            },
                        },
                        {
                            "type": "Feature",
                            "properties": {"NUTS_ID": "FR", "value": 123.4},
                            "geometry": {
                                "type": "Polygon",
                                "coordinates": [
                                    [[2.0, 48.0], [3.0, 48.0], [3.0, 49.0], [2.0, 48.0]]
                                ],
                            },
                        },
                    ],
                },
            )
        )
    )

    assert response.payload["renderingMode"] == "choropleth"
    assert response.payload["metric"] == "population_density"
    assert response.payload["vintage"] == "2024"
    assert response.payload["marginOfError"] == 1.5
    assert response.payload["source"] == "Eurostat"
    assert len(response.payload["legendBins"]) == 4
    assert response.result_type == "features"
    assert (
        response.payload["features"]
        == response.payload["featureCollection"]["features"]
    )
    feature = response.payload["features"][0]
    assert feature["properties"]["metric"] == "population_density"
    assert feature["properties"]["marginOfError"] == 1.5


###############################################################################
def test_eurostat_provider_describes_nuts_ingestion_payload() -> None:
    response = run_async_in_thread(
        EurostatProvider().fetch(
            ProviderRequest(
                capability_id="eurostat_nuts_regions",
                params={"source_url": "https://example.test/nuts.geojson"},
            )
        )
    )

    assert response.payload["renderingMode"] == "vector-tile"
    assert response.payload["status"] == "dataset-ingestion"
    assert response.payload["joinKey"] == "NUTS_ID"


# --- test_soilgrids_provider.py ---


###############################################################################
@pytest.mark.parametrize(
    ("params", "prop", "depth", "quantile", "raw", "unit"),
    [
        ({}, "phh2o", "0-5cm", "mean", 71, "pH"),
        ({"property": "ocs"}, "ocs", "0-30cm", "mean", 150, "kg/m2"),
        (
            {"property": "clay", "depth": "30-60cm", "quantile": "Q0.95"},
            "clay",
            "30-60cm",
            "Q0.95",
            320,
            "%",
        ),
    ],
)
def test_soilgrids_samples_bbox_center(
    params: dict[str, str], prop: str, depth: str, quantile: str, raw: int, unit: str
) -> None:
    async def fetcher(url: str, _headers: dict[str, str] | None = None) -> object:
        assert parse_qs(urlsplit(url).query) == {
            "lat": ["47.400000"],
            "lon": ["8.550000"],
            "property": [prop],
            "depth": [depth],
            "value": [quantile],
        }
        return {
            "properties": {
                "layers": [
                    {
                        "name": prop,
                        "unit_measure": {"d_factor": 10, "target_units": unit},
                        "depths": [{"label": depth, "values": {quantile: raw}}],
                    }
                ]
            }
        }

    response = asyncio.run(
        SoilGridsProvider(fetcher=fetcher).fetch(
            ProviderRequest(
                capability_id="soilgrids_soil_properties",
                bbox=(8.50, 47.35, 8.60, 47.45),
                params=params,
            )
        )
    )
    assert response.payload["value"] == raw / 10
    assert response.payload["unit"] == unit
    assert response.payload["spatialResolution"] == "250 m"


###############################################################################
@pytest.mark.parametrize(
    ("provider", "capability_id"),
    [
        (SoilGridsProvider(), "soilgrids_soil_properties"),
        (OpenMeteoProvider(), "get_weather_forecast"),
    ],
)
def test_point_providers_require_a_sampling_location(provider, capability_id) -> None:
    with pytest.raises(ProviderLocationRequiredError):
        asyncio.run(provider.fetch(ProviderRequest(capability_id=capability_id)))


###############################################################################
def test_soilgrids_manifest_and_runtime_profile_are_loaded() -> None:
    loaded = GeospatialManifestLoader().load_all()

    capability = next(
        item for item in loaded["overlays"] if item["id"] == "soilgrids_soil_properties"
    )
    profile = next(
        item
        for item in loaded["runtime_profiles"]
        if item["capability_id"] == "soilgrids_soil_properties"
    )

    assert capability["provider"] == "soilgrids"
    assert capability["capabilityKind"] == "analysis-tool"
    assert capability["renderingMode"] == "metadata-only"
    assert profile["enabled_by_default"] is True
    assert profile["supports_map"] is False
    assert profile["supports_direct_text"] is True
    assert profile["auth_required"] is False


###############################################################################
def test_soilgrids_is_available_to_runtime_and_provider_registries() -> None:
    runtime_registry = RuntimeRegistry()
    provider_registry = ProviderRegistry()

    assert runtime_registry.is_enabled("soilgrids_soil_properties") is True
    assert runtime_registry.supports_mode("soilgrids_soil_properties", "map") is False
    assert runtime_registry.supports_mode("soilgrids_soil_properties", "text") is True
    assert runtime_registry.access_available("soilgrids_soil_properties") is True
    assert isinstance(provider_registry.get("soilgrids"), SoilGridsProvider)


###############################################################################
@pytest.mark.asyncio
async def test_gdacs_events_are_reported_points_filtered_by_type_level_and_bbox():
    urls: list[str] = []

    async def fetcher(url, headers=None):
        urls.append(url)

        def event(eid, lon, lat, country):
            return {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [lon, lat]},
                "properties": {
                    "eventtype": "FL",
                    "eventid": eid,
                    "episodeid": 1,
                    "name": f"Flood in {country}",
                    "alertlevel": "Orange",
                    "alertscore": 2,
                    "country": country,
                    "fromdate": "2026-11-05T00:00:00",
                    "todate": "2026-11-09T00:00:00",
                    "severitydata": {
                        "severity": 0,
                        "severitytext": "Magnitude 0",
                        "severityunit": "",
                    },
                    "url": {
                        "report": f"https://www.gdacs.org/report.aspx?eventid={eid}"
                    },
                },
            }

        return {
            "type": "FeatureCollection",
            "features": [
                event(1, 105.8, 21.0, "Vietnam"),
                event(2, -60.0, -10.0, "Brazil"),
            ],
        }

    response = await GDACSProvider(fetcher=fetcher).fetch(
        ProviderRequest(
            capability_id="gdacs_disaster_events",
            bbox=(90.0, -11.0, 141.0, 29.0),
            params={"live": True, "categories": ["flood", "orange"]},
        )
    )
    assert (
        urls[0].startswith(GDACS_EVENTS_URL)
        and "eventlist=FL" in urls[0]
        and "alertlevel=Orange" in urls[0]
    )
    # A short page ends paging: only the first parallel wave is requested.
    assert "pagenumber=1" in urls[0] and len(urls) <= 5
    [event] = response.payload["features"]
    assert event["country"] == "Vietnam" and event["alert_level"] == "Orange"
    assert (
        event["footprint_basis"] == "reported_point"
        and event["time"] == "2026-11-05T00:00:00Z"
    )
    assert response.coverage["footprint_basis"] == "reported_point"

    with pytest.raises(ProviderInvalidQueryError):
        await GDACSProvider(fetcher=fetcher).fetch(
            ProviderRequest(
                capability_id="gdacs_disaster_events",
                params={"categories": ["tsunami"]},
            )
        )


###############################################################################
@pytest.mark.asyncio
async def test_gdacs_requests_every_alert_level_and_pages_to_a_bounded_cap():
    urls: list[str] = []

    async def full_pages(url, headers=None):
        urls.append(url)
        page = int(url.rsplit("pagenumber=", 1)[1])
        return {
            "type": "FeatureCollection",
            "features": [
                {
                    "geometry": {"type": "Point", "coordinates": [0, 0]},
                    "properties": {
                        "eventtype": "EQ",
                        "eventid": page * 1000 + index,
                        "episodeid": 1,
                        "alertlevel": "Green",
                    },
                }
                for index in range(100)
            ],
        }

    response = await GDACSProvider(fetcher=full_pages).fetch(
        ProviderRequest(capability_id="gdacs_disaster_events")
    )
    assert "alertlevel=Green%3BOrange%3BRed" in urls[0] and len(urls) == 10
    assert len(response.payload["features"]) == 1000
    assert (
        response.coverage["truncated"] is True
        and "capped at 1000" in response.warnings[0]
    )


###############################################################################
@pytest.mark.asyncio
async def test_geoboundaries_resolves_country_rewrites_geometry_host_and_filters_bbox():
    urls: list[str] = []

    def ring(west: float) -> list[list[float]]:
        return [
            [west, 45.0],
            [west + 1, 45.0],
            [west + 1, 46.0],
            [west, 46.0],
            [west, 45.0],
        ]

    async def fetcher(url, headers=None):
        urls.append(url)
        if url.endswith("/ADM2/"):
            return json.dumps(
                {
                    "admUnitCount": "2",
                    "boundarySource": "ISTAT",
                    "boundaryLicense": "CC BY 3.0",
                    "simplifiedGeometryGeoJSON": "https://github.com/wmgeolab/geoBoundaries/raw/abc/ITA_ADM2.geojson",
                }
            ).encode()
        return json.dumps(
            {
                "type": "FeatureCollection",
                "features": [
                    {
                        "type": "Feature",
                        "properties": {
                            "shapeName": name,
                            "shapeID": name,
                            "shapeISO": "",
                        },
                        "geometry": {"type": "Polygon", "coordinates": [ring(west)]},
                    }
                    for name, west in (("Piemonte", 7.0), ("Veneto", 11.0))
                ],
            }
        ).encode()

    response = await GeoBoundariesProvider(fetcher=fetcher).fetch(
        ProviderRequest(
            capability_id="geoboundaries_admin",
            bbox=(6.5, 44.5, 8.5, 46.5),
            params={"country": "Italy", "admin_level": 2},
        )
    )
    assert urls == [
        "https://www.geoboundaries.org/api/current/gbOpen/ITA/ADM2/",
        GITHUB_MEDIA_PREFIX + "abc/ITA_ADM2.geojson",
    ]
    [unit] = response.payload["features"]
    assert unit["properties"] == {
        "name": "Piemonte",
        "shape_iso": None,
        "shape_id": "Piemonte",
        "admin_level": 2,
        "country_iso3": "ITA",
    }
    assert "Source: ISTAT (CC BY 3.0)" in response.attribution
    assert (
        country_iso3("CH") == "CHE"
        and country_iso3("che") == "CHE"
        and country_iso3("Atlantis") is None
    )


###############################################################################
@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/x.geojson",
        "https://github.com/wmgeolab/geoBoundaries/raw/../evil",
    ],
)
def test_geoboundaries_refuses_geometry_links_off_the_repository(url):
    with pytest.raises(ProviderMalformedPayloadError):
        media_url(url)


###############################################################################
def test_geoboundaries_accepts_its_own_snapshot_host():
    # Live 2026-12-06: the API now links geometry on geoboundaries.org.
    url = "https://www.geoboundaries.org/data/snapshots/ITA/ADM2/geoBoundaries-ITA-ADM2_simplified.geojson"

    assert media_url(url) == url


###############################################################################
@pytest.mark.asyncio
async def test_geoboundaries_rejects_oversized_levels_before_downloading_geometry():
    urls: list[str] = []

    async def fetcher(url, headers=None):
        urls.append(url)
        return json.dumps(
            {"admUnitCount": "7904", "simplifiedGeometryGeoJSON": ""}
        ).encode()

    with pytest.raises(ProviderInvalidQueryError, match="lower admin_level"):
        await GeoBoundariesProvider(fetcher=fetcher).fetch(
            ProviderRequest(
                capability_id="geoboundaries_admin",
                params={"country": "IT", "admin_level": 3},
            )
        )
    assert len(urls) == 1


###############################################################################
@pytest.mark.asyncio
async def test_jrc_surface_water_is_a_render_only_tile_descriptor():
    response = await JRCSurfaceWaterProvider().fetch(
        ProviderRequest(capability_id="jrc_surface_water_change")
    )
    assert (
        response.result_type == "raster"
        and response.coverage["numeric_values"] is False
    )
    assert response.payload["tileUrl"].endswith("/tiles2024/change/{z}/{x}/{y}.png")
    assert (
        response.payload["maxZoom"] == 13 and "EC JRC/Google" in response.attribution[0]
    )
    with pytest.raises(ProviderInvalidQueryError):
        await JRCSurfaceWaterProvider().fetch(
            ProviderRequest(capability_id="jrc_surface_water_extent")
        )

    since_1980 = await JRCSurfaceWaterProvider().fetch(
        ProviderRequest(
            capability_id="jrc_surface_water_change",
            time=datetime(1980, 1, 1, tzinfo=UTC),
        )
    )
    assert (
        since_1980.coverage["temporal_scope_satisfied"] is True
        and since_1980.coverage["period_composite"] is True
    )
    assert "starts in 1984" in since_1980.warnings[0]
    future = await JRCSurfaceWaterProvider().fetch(
        ProviderRequest(
            capability_id="jrc_surface_water_change",
            time=datetime(2025, 6, 1, tzinfo=UTC),
        )
    )
    assert future.coverage["temporal_scope_satisfied"] is False


# --- QA group A regressions ---


###############################################################################
def _alert(alert_id: str, message_type: str = "Alert") -> dict:
    return {
        "id": alert_id,
        "properties": {"event": "Winter Weather Advisory", "messageType": message_type},
        "geometry": {
            "type": "Polygon",
            "coordinates": [[[0.0, 0.0], [1.0, 0.0], [1.0, 1.0], [0.0, 0.0]]],
        },
    }


###############################################################################
def test_noaa_alerts_cover_a_large_area_by_state_and_reject_foreign_areas() -> None:
    urls: list[str] = []

    async def fetcher(url: str, headers=None):  # noqa: ANN001
        urls.append(url)
        if "/zones?" in url:
            area = "AK" if "64.0000,-150.0000" in url else "PK"
            return {"features": [{"properties": {"id": f"{area}Z001"}}]}
        return {"type": "FeatureCollection", "features": [_alert("same", "Update")]}

    request = ProviderRequest(
        capability_id="noaa_weather_alerts",
        bbox=(170.0, 50.0, -160.0, 56.0),  # across the antimeridian
        params={"live": True, "latitude": 64.0, "longitude": -150.0},
    )
    response = run_async_in_thread(NOAAProvider(fetcher=fetcher).fetch(request))

    sampled = [url.split("point=")[1].split(",")[1] for url in urls if "point=" in url]
    assert len(sampled) > 4 and all(-180 <= float(item) <= 180 for item in sampled)
    assert urls[-1].endswith("status=actual&area=AK,PK")
    assert response.payload["totalResults"] == 1  # an Update is still active
    assert response.coverage == {"truncated": True} and response.warnings

    async def outside(url: str, headers=None):  # noqa: ANN001
        raise ProviderInvalidQueryError("out of bounds")

    with pytest.raises(ProviderInvalidQueryError, match="United States"):
        run_async_in_thread(NOAAProvider(fetcher=outside).fetch(request))


###############################################################################
def test_noaa_coops_survives_a_rejecting_station_and_falls_back_on_datum() -> None:
    urls: list[str] = []

    async def fetcher(url: str, headers=None):  # noqa: ANN001
        urls.append(url)
        if "stations.json" in url:
            return {
                "stations": [
                    {"id": "100", "name": "Tidal", "lat": 40.0, "lng": -74.0},
                    {"id": "200", "name": "Lake", "lat": 40.1, "lng": -74.0},
                    {"id": "300", "name": "Broken", "lat": 40.2, "lng": -74.0},
                ]
            }
        query = parse_qs(urlsplit(url).query)
        station, datum = query["station"][0], query["datum"][0]
        if station == "300" or (station == "200" and datum == "MLLW"):
            raise ProviderInvalidQueryError("There is no MLLW for the station")
        return {"data": [{"t": "2026-12-15 10:00", "v": "1.5", "q": "p"}]}

    response = run_async_in_thread(
        NOAAProvider(fetcher=fetcher).fetch(
            ProviderRequest(
                capability_id="noaa_coops_water_levels",
                bbox=(-75.0, 39.0, -73.0, 41.0),
                time=datetime(2026, 12, 10, tzinfo=UTC),
                params={"live": True, "end_time_iso": "2026-12-11T00:00:00Z"},
            )
        )
    )

    by_id = {item["id"]: item for item in response.payload["features"]}
    assert set(by_id) == {"100", "200"}
    assert by_id["100"]["metadata"]["datum"] == "MLLW"
    assert by_id["200"]["metadata"]["datum"] == "IGLD"
    assert any("'300'" in warning for warning in response.warnings)
    data_query = parse_qs(urlsplit(urls[-1]).query)
    assert data_query["begin_date"] == ["20261210 00:00"]
    assert data_query["end_date"] == ["20261211 00:00"]
    with pytest.raises(ProviderInvalidQueryError, match="area"):
        run_async_in_thread(
            NOAAProvider(fetcher=fetcher).fetch(
                ProviderRequest(
                    capability_id="noaa_coops_water_levels", params={"live": True}
                )
            )
        )


###############################################################################
def test_usgs_gauges_and_quakes_bound_the_query_by_area_or_radius() -> None:
    urls: list[str] = []

    async def fetcher(url: str, headers=None):  # noqa: ANN001
        urls.append(url)
        return {"type": "FeatureCollection", "features": []}

    near = {"latitude": 38.9, "longitude": -77.1, "radius_m": 20_000, "live": True}
    run_async_in_thread(
        USGSProvider(fetcher=fetcher).fetch(
            ProviderRequest(capability_id="usgs_water_gauges", params=near)
        )
    )
    run_async_in_thread(
        USGSProvider(fetcher=fetcher).fetch(
            ProviderRequest(
                capability_id="usgs_earthquakes",
                time=datetime(2026, 12, 1, tzinfo=UTC),
                params=near,
            )
        )
    )

    assert all("bbox=-77." in urls[0] for _ in [0])
    assert "minlongitude=-77." in urls[1] and "maxlatitude=39." in urls[1]
    with pytest.raises(ProviderInvalidQueryError, match="area"):
        run_async_in_thread(
            USGSProvider(fetcher=fetcher).fetch(
                ProviderRequest(
                    capability_id="usgs_water_gauges", params={"live": True}
                )
            )
        )


###############################################################################
def test_gdacs_reads_pages_in_parallel_and_discloses_an_exhausted_time_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def page(count: int) -> dict:
        return {
            "type": "FeatureCollection",
            "features": [
                {
                    "geometry": {"type": "Point", "coordinates": [1.0, 2.0]},
                    "properties": {"eventtype": "EQ", "eventid": number},
                }
                for number in range(count)
            ],
        }

    async def fast(url: str, headers=None):  # noqa: ANN001
        return page(100) if "pagenumber=1" in url else page(5)

    complete = run_async_in_thread(
        GDACSProvider(fetcher=fast).fetch(
            ProviderRequest(capability_id="gdacs_disaster_events")
        )
    )
    assert complete.result_status == "ok" and not complete.warnings

    async def slow(url: str, headers=None):  # noqa: ANN001
        if "pagenumber=1" in url:
            return page(100)
        await asyncio.sleep(5)
        return page(100)

    monkeypatch.setattr(
        "server.services.geospatial.providers.gdacs.GDACS_TIME_BUDGET_SECONDS", 0.2
    )
    partial = run_async_in_thread(
        GDACSProvider(fetcher=slow).fetch(
            ProviderRequest(capability_id="gdacs_disaster_events")
        )
    )
    assert partial.result_status == "partial" and partial.partial
    assert (
        partial.coverage["truncated"] is True and "time budget" in partial.warnings[0]
    )

    async def silent(url: str, headers=None):  # noqa: ANN001
        await asyncio.sleep(5)

    # No answer at all is an outage, never "no events".
    with pytest.raises(ProviderTimeoutError):
        run_async_in_thread(
            GDACSProvider(fetcher=silent).fetch(
                ProviderRequest(capability_id="gdacs_disaster_events")
            )
        )


###############################################################################
def test_census_hydrography_includes_areal_water_and_demographics_is_keyless_geometry() -> (
    None
):
    from server.services.geospatial.providers.census import CensusProvider

    urls: list[str] = []

    async def fetcher(url: str, headers=None):  # noqa: ANN001
        urls.append(url)
        return {
            "type": "FeatureCollection",
            "features": [{"type": "Feature", "properties": {"GEOID": "1"}}],
        }

    bbox = (-120.15, 38.95, -119.93, 39.25)
    water = run_async_in_thread(
        CensusProvider(fetcher=fetcher).fetch(
            ProviderRequest(
                capability_id="census_tigerweb_hydrography",
                bbox=bbox,
                params={"live": True},
            )
        )
    )
    assert [url.split("/MapServer/")[1][:1] for url in urls] == ["0", "1"]
    assert {
        item["properties"]["hydrography_layer"] for item in water.payload["features"]
    } == {"linear", "areal"}

    urls.clear()
    geometry = run_async_in_thread(
        CensusProvider(fetcher=fetcher).fetch(  # no api key configured
            ProviderRequest(
                capability_id="census_tigerweb_demographics",
                bbox=bbox,
                params={"live": True, "filters": {"geography": "tract"}},
            )
        )
    )
    assert geometry.result_type == "features" and "Tracts_Blocks" in urls[0]
    assert geometry.applied_filters == ["geography"]
    assert water.applied_filters == []
    assert all("api.census.gov" not in url for url in urls)


###############################################################################
@pytest.mark.parametrize(
    ("provider", "capability_id"),
    [
        (NOAAProvider(), "noaa_radar"),
        (FEMAProvider(), "fema_nfhl_flood_zones"),
    ],
)
def test_us_only_raster_layers_reject_an_area_outside_their_coverage(
    provider, capability_id: str
) -> None:
    rome = (12.4, 41.8, 12.6, 42.0)
    with pytest.raises(ProviderInvalidQueryError, match="United States"):
        run_async_in_thread(
            provider.fetch(ProviderRequest(capability_id=capability_id, bbox=rome))
        )
    inside = run_async_in_thread(
        provider.fetch(
            ProviderRequest(
                capability_id=capability_id, bbox=(-95.4, 29.7, -95.3, 29.8)
            )
        )
    )
    assert inside.result_type == "raster"

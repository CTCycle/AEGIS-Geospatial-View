from __future__ import annotations
from tests.conftest import run_async_in_thread
import pytest
from io import BytesIO
import re
import time
import httpx
from datetime import UTC, date, datetime, timedelta
from email.utils import format_datetime
from server.services.geospatial.cache import GeospatialCache
from server.services.geospatial.provider_registry import ProviderRegistry
from server.services.geospatial.overpass import (
    OverpassInvalidQueryError,
    OverpassRateLimitError,
    OverpassRequestError,
)
from server.services.geospatial.providers.base import (
    ProviderAuthError,
    ProviderInvalidQueryError,
    ProviderRateLimitError,
    ProviderRequest,
    ProviderUnavailableError,
    ProviderResponse,
    response_without_credentials,
    safe_request_params,
    ProviderMalformedPayloadError,
    ProviderUnsupportedError,
)
from server.services.geospatial.providers.arcgis_rest import ArcGISRestProvider
from server.services.geospatial.providers.census import CensusProvider
from server.services.geospatial.providers.nasa_gibs import NASAGIBSProvider
from server.services.geospatial.providers.openaq import OpenAQProvider
from server.services.geospatial.providers.openmeteo import OpenMeteoProvider
from server.services.geospatial.providers.overpass import OverpassProvider
from server.services.geospatial.providers.pvgis import PVGISProvider
from server.services.geospatial.providers.tomtom import (
    TomTomProvider,
    build_tomtom_tile_url,
)
from server.services.geospatial.providers.windy_webcams import WindyWebcamsProvider
from server.services.agent.capability_execution import (
    _response_summary,
    CapabilityExecutionService,
    ToolExecutionContext,
)
from server.services.geospatial.providers.openchargemap import OpenChargeMapProvider
from server.services.geospatial.providers.opentripmap import OpenTripMapProvider
from server.services.geospatial.providers.ourairports import OurAirportsProvider
from server.services.geospatial.providers.nominatim import NominatimProvider
from server.services.geospatial.providers.mobility_database import (
    MobilityDatabaseProvider,
)
from urllib.parse import parse_qs, urlsplit
from server.services.geospatial.openaq import OpenAQRequestError, OpenAQService
from server.common.time import parse_retry_after
from server.services.geospatial.providers import http as provider_http
from server.services.geospatial.providers.local_open_data import LocalOpenDataProvider
from server.services.geospatial.providers.noaa import NOAAProvider

# --- test_geospatial_provider_adapters_core.py ---


###############################################################################
class _OpenMeteoService:
    # -------------------------------------------------------------------------
    async def get_weather_forecast(self, *, latitude: float, longitude: float):
        return {
            "kind": "weather_forecast",
            "latitude": latitude,
            "longitude": longitude,
            "timezone": "Europe/Rome",
            "current": {
                "temperature_2m": 18,
                "wind_speed_10m": 7,
                "wind_direction_10m": 270,
                "surface_pressure": 1008,
                "relative_humidity_2m": 55,
            },
            "hourly_preview": [
                {
                    "time": "2026-05-11T00:00",
                    "temperature_2m": 18,
                    "wind_speed_10m": 7,
                    "wind_direction_10m": 270,
                }
            ],
            "resolved_at": "2026-05-11T00:00:00+00:00",
            "attribution": "Data from Open-Meteo",
        }

    # -------------------------------------------------------------------------
    async def get_air_quality_forecast(self, *, latitude: float, longitude: float):
        return {
            "kind": "air_quality_forecast",
            "latitude": latitude,
            "longitude": longitude,
            "timezone": "Europe/Rome",
            "hourly_preview": [
                {
                    "time": "2026-05-11T00:00",
                    "pm2_5": 8,
                    "pm10": 12,
                    "nitrogen_dioxide": 20,
                    "ozone": 60,
                }
            ],
            "resolved_at": "2026-05-11T00:00:00+00:00",
            "attribution": "Data from Open-Meteo",
        }


###############################################################################
class _OverpassService:
    default_radius_m = 1000.0
    calls: list[dict[str, object]]

    # -------------------------------------------------------------------------
    def __init__(self) -> None:
        self.calls = []

    # -------------------------------------------------------------------------
    async def get_nearby_poi(self, **kwargs):  # noqa: ANN003
        self.calls.append(dict(kwargs))
        return {
            "items": [
                {
                    "id": "1",
                    "name": "Clinic",
                    "amenity": "clinic",
                    "latitude": kwargs["latitude"],
                    "longitude": kwargs["longitude"],
                }
            ],
            "resolved_at": "2026-05-11T00:00:00+00:00",
            "attribution": "OSM",
        }


###############################################################################
class _OpenAQService:
    default_radius_m = 25000.0

    # -------------------------------------------------------------------------
    def __init__(self) -> None:
        self.calls: list[dict[str, float]] = []

    # -------------------------------------------------------------------------
    async def get_nearby_measurements(self, *, lat: float, lon: float, radius_m: float):
        self.calls.append({"lat": lat, "lon": lon, "radius_m": radius_m})
        return {
            "locations": [
                {
                    "id": 10,
                    "name": "Station",
                    "latitude": lat,
                    "longitude": lon,
                    "measurements": {
                        "pm25": {"value": 8.0, "unit": "ug/m3"},
                        "no2": {"value": 18.0, "unit": "ug/m3"},
                    },
                    "distance_m": 120,
                }
            ],
            "summary": {"pm25": {"mean": 8.0}, "no2": {"mean": 18.0}},
            "center": {"latitude": lat, "longitude": lon},
            "attribution": "OpenAQ",
        }


###############################################################################
class _PVGISService:
    # -------------------------------------------------------------------------
    async def get_point_estimate(
        self, latitude: float, longitude: float, *_angles: object
    ):
        return {
            "latitude": latitude,
            "longitude": longitude,
            "yearly_kwh_per_kwp_estimate": 1234.5,
            "raw": {"monthly": []},
            "attribution": "PVGIS",
        }


GIBS_WMTS_XML = """<?xml version="1.0"?>
<Capabilities xmlns="http://www.opengis.net/wmts/1.0" xmlns:ows="http://www.opengis.net/ows/1.1">
  <Contents>
    <Layer>
      <ows:Title>VIIRS true color</ows:Title>
      <ows:Identifier>VIIRS_SNPP_CorrectedReflectance_TrueColor</ows:Identifier>
      <Style isDefault="true"><ows:Identifier>default</ows:Identifier></Style>
      <Format>image/png</Format>
      <Dimension>
        <ows:Identifier>Time</ows:Identifier>
        <Default>2026-05-10</Default>
        <Value>2026-05-01/2026-05-10/P1D</Value>
      </Dimension>
      <TileMatrixSetLink><TileMatrixSet>GoogleMapsCompatible_Level9</TileMatrixSet></TileMatrixSetLink>
    </Layer>
  </Contents>
</Capabilities>
"""


GIBS_WMS_XML = """<?xml version="1.0"?>
<WMS_Capabilities xmlns="http://www.opengis.net/wms">
  <Capability>
    <Request><GetMap><Format>image/png</Format></GetMap></Request>
    <Layer>
      <Layer queryable="0">
        <Name>VIIRS_SNPP_CorrectedReflectance_TrueColor</Name>
        <Title>VIIRS true color WMS</Title>
        <CRS>EPSG:3857</CRS>
        <Style><Name>default</Name></Style>
        <Dimension name="time" default="2026-05-10">2026-05-01/2026-05-10/P1D</Dimension>
      </Layer>
    </Layer>
  </Capability>
</WMS_Capabilities>
"""


###############################################################################
async def _gibs_capabilities_fetcher(url: str, headers: dict[str, str] | None = None):
    del headers
    return GIBS_WMTS_XML if "wmts" in url else GIBS_WMS_XML


###############################################################################
def test_openmeteo_provider_selects_weather_or_air_quality() -> None:
    provider = OpenMeteoProvider(service=_OpenMeteoService())  # type: ignore[arg-type]

    weather = run_async_in_thread(
        provider.fetch(
            ProviderRequest(
                capability_id="openmeteo_weather_forecast",
                params={"latitude": 41.9, "longitude": 12.5},
            )
        )
    )
    air = run_async_in_thread(
        provider.fetch(
            ProviderRequest(
                capability_id="openmeteo_air_quality_forecast",
                params={"latitude": 41.9, "longitude": 12.5},
            )
        )
    )

    assert weather.payload["kind"] == "weather_forecast"
    assert weather.payload["features"][0]["name"] == "Open-Meteo weather forecast"
    assert weather.payload["features"][0]["category"] == "weather"
    assert weather.payload["renderingMode"] == "clustered-points"
    assert air.payload["kind"] == "air_quality_forecast"
    assert air.payload["renderingMode"] == "clustered-points"
    assert air.payload["features"][0]["metadata"]["pollutantSymbols"]["pm25"] == 8


###############################################################################
def test_openmeteo_provider_returns_wind_arrow_features() -> None:
    provider = OpenMeteoProvider(service=_OpenMeteoService())  # type: ignore[arg-type]

    response = run_async_in_thread(
        provider.fetch(
            ProviderRequest(
                capability_id="openmeteo_pressure_humidity_wind",
                params={"latitude": 41.9, "longitude": 12.5},
            )
        )
    )

    assert response.payload["renderingMode"] == "clustered-points"
    feature = response.payload["features"][0]
    assert feature["category"] == "wind"
    assert feature["metadata"]["windArrow"] == {"speed": 7, "direction": 270}
    assert feature["metadata"]["pressure"] == 1008


###############################################################################
def test_openmeteo_provider_preserves_zero_measurements() -> None:

    ###############################################################################
    class _ZeroWeatherService(_OpenMeteoService):
        # -------------------------------------------------------------------------
        async def get_weather_forecast(self, *, latitude: float, longitude: float):
            return {
                "kind": "weather_forecast",
                "latitude": latitude,
                "longitude": longitude,
                "current": {
                    "relative_humidity_2m": 0,
                    "surface_pressure": 0,
                    "wind_speed_10m": 0,
                    "wind_direction_10m": 0,
                    "wind_gusts_10m": 0,
                },
                "hourly_preview": [{"time": "2026-05-11T00:00"}],
                "result_status": "partial",
                "partial": True,
                "source_url": "https://weather.example/forecast",
            }

    response = run_async_in_thread(
        OpenMeteoProvider(service=_ZeroWeatherService()).fetch(  # type: ignore[arg-type]
            ProviderRequest(
                capability_id="openmeteo_pressure_humidity_wind",
                params={"latitude": 43.817, "longitude": 7.777},
            )
        )
    )

    feature = response.payload["features"][0]
    assert feature["relative_humidity_2m"] == 0
    assert feature["metadata"]["humidity"] == 0
    assert feature["surface_pressure"] == 0
    assert feature["metadata"]["windArrow"] == {"speed": 0, "direction": 0}
    assert response.result_status == "partial"


###############################################################################
def test_openmeteo_provider_preserves_hourly_forecast_alongside_map_feature() -> None:
    forecast = [
        {"time": f"2026-05-11T{hour:02d}:00", "temperature_2m": 18 + hour}
        for hour in range(24)
    ]

    ###############################################################################
    class _HourlyWeatherService(_OpenMeteoService):
        # -------------------------------------------------------------------------
        async def get_weather_forecast(self, *, latitude: float, longitude: float):
            return {
                "kind": "weather_forecast",
                "latitude": latitude,
                "longitude": longitude,
                "hourly_preview": forecast[:6],
                "hourly_forecast": forecast,
                "result_status": "ok",
                "partial": False,
            }

    response = run_async_in_thread(
        OpenMeteoProvider(service=_HourlyWeatherService()).fetch(  # type: ignore[arg-type]
            ProviderRequest(
                capability_id="get_weather_forecast",
                params={"latitude": 41.9, "longitude": 12.5},
            )
        )
    )

    assert response.payload["hourlyForecast"] == forecast
    assert len(response.payload["features"]) == 1


###############################################################################
def test_overpass_provider_normalizes_poi_features_from_bbox() -> None:
    service = _OverpassService()
    provider = OverpassProvider(service=service)  # type: ignore[arg-type]

    response = run_async_in_thread(
        provider.fetch(
            ProviderRequest(
                capability_id="overpass_poi_amenities",
                bbox=(12.0, 41.0, 13.0, 42.0),
            )
        )
    )

    assert response.payload["renderingMode"] == "clustered-points"
    assert response.payload["features"][0]["category"] == "clinic"
    assert service.calls[0]["amenity_tags"] is None


###############################################################################
def test_overpass_provider_maps_supported_amenity_groups() -> None:
    service = _OverpassService()
    provider = OverpassProvider(service=service)  # type: ignore[arg-type]

    run_async_in_thread(
        provider.fetch(
            ProviderRequest(
                capability_id="overpass_poi_amenities",
                bbox=(12.0, 41.0, 13.0, 42.0),
                params={"category": "healthcare"},
            )
        )
    )

    assert service.calls[0]["amenity_tags"] == [
        "hospital",
        "clinic",
        "pharmacy",
        "doctors",
    ]


###############################################################################
def test_overpass_provider_maps_nested_specific_category_to_service_filter() -> None:
    service = _OverpassService()
    provider = OverpassProvider(service=service)  # type: ignore[arg-type]

    run_async_in_thread(
        provider.fetch(
            ProviderRequest(
                capability_id="overpass_poi_amenities",
                bbox=(12.0, 41.0, 13.0, 42.0),
                params={"filters": {"category": "pharmacy"}},
            )
        )
    )

    assert service.calls[0]["amenity_tags"] is None
    assert service.calls[0]["categories"] == ["pharmacy"]


###############################################################################
@pytest.mark.parametrize(
    ("params", "categories", "applied"),
    [
        (
            {"filters": {"poi_categories": ["pharmacy"]}},
            ["pharmacy"],
            ["poi_categories"],
        ),
        ({"filters": {"categories": ["pharmacy"]}}, ["pharmacy"], ["categories"]),
        ({"categories": ["pharmacy", "hospital"]}, ["pharmacy", "hospital"], []),
        ({"query": "pharmacies"}, ["pharmacies"], []),
        ({"query": "somewhere quiet"}, None, []),
    ],
)
def test_overpass_provider_reads_every_offered_category_name(
    params, categories, applied
) -> None:
    # Live 2026-12-26: ``filters.poi_categories`` went unread, so a pharmacy
    # search returned restaurants and cafes.
    service = _OverpassService()
    response = run_async_in_thread(
        OverpassProvider(service=service).fetch(  # type: ignore[arg-type]
            ProviderRequest(
                capability_id="overpass_poi_amenities",
                bbox=(12.0, 41.0, 13.0, 42.0),
                params=params,
            )
        )
    )

    assert service.calls[0]["categories"] == categories
    assert response.applied_filters == applied


###############################################################################
def test_overpass_provider_propagates_rate_limits_and_timeouts() -> None:

    ###############################################################################
    class _RateLimitedService(_OverpassService):
        # -------------------------------------------------------------------------
        async def get_nearby_poi(self, **kwargs):  # noqa: ANN003
            raise OverpassRateLimitError("limited")

    ###############################################################################
    class _TimeoutService(_OverpassService):
        # -------------------------------------------------------------------------
        async def get_nearby_poi(self, **kwargs):  # noqa: ANN003
            raise OverpassRequestError("timed out")

    with pytest.raises(ProviderRateLimitError):
        run_async_in_thread(
            OverpassProvider(service=_RateLimitedService()).fetch(  # type: ignore[arg-type]
                ProviderRequest(
                    capability_id="overpass_poi_amenities",
                    bbox=(12.0, 41.0, 13.0, 42.0),
                )
            )
        )
    with pytest.raises(ProviderUnavailableError):
        run_async_in_thread(
            OverpassProvider(service=_TimeoutService()).fetch(  # type: ignore[arg-type]
                ProviderRequest(
                    capability_id="overpass_poi_amenities",
                    bbox=(12.0, 41.0, 13.0, 42.0),
                )
            )
        )


###############################################################################
def test_overpass_provider_distinguishes_invalid_query_from_transport_failure() -> None:

    ###############################################################################
    class _InvalidQueryService(_OverpassService):
        # -------------------------------------------------------------------------
        async def get_nearby_poi(self, **kwargs):  # noqa: ANN003
            raise OverpassInvalidQueryError("unsupported category")

    with pytest.raises(ProviderInvalidQueryError):
        run_async_in_thread(
            OverpassProvider(service=_InvalidQueryService()).fetch(  # type: ignore[arg-type]
                ProviderRequest(
                    capability_id="overpass_poi_amenities",
                    bbox=(12.0, 41.0, 13.0, 42.0),
                )
            )
        )


###############################################################################
@pytest.mark.parametrize(
    ("params", "warned"),
    [
        ({}, False),
        ({"categories": ["hospital"]}, False),
        ({"categories": ["lidos"]}, True),
    ],
)
def test_overpass_provider_returns_empty_result(params, warned) -> None:

    ###############################################################################
    class _EmptyService(_OverpassService):
        # -------------------------------------------------------------------------
        async def get_nearby_poi(self, **kwargs):  # noqa: ANN003
            return {"items": [], "attribution": "OSM"}

    response = run_async_in_thread(
        OverpassProvider(service=_EmptyService()).fetch(  # type: ignore[arg-type]
            ProviderRequest(
                capability_id="overpass_poi_amenities",
                bbox=(12.0, 41.0, 13.0, 42.0),
                params=params,
            )
        )
    )

    # An unlisted word that matched nothing may only be the wrong tag.
    assert any("key=value" in item for item in response.warnings) is warned
    assert response.payload["features"] == []
    assert response.payload["totalResults"] == 0


###############################################################################
def test_openaq_provider_returns_station_features() -> None:
    provider = OpenAQProvider(api_key="openaq-test", service=_OpenAQService())  # type: ignore[arg-type]

    response = run_async_in_thread(
        provider.fetch(
            ProviderRequest(
                capability_id="openaq_air_quality",
                params={"latitude": 41.9, "longitude": 12.5},
            )
        )
    )

    assert response.payload["features"][0]["measurements"]["pm25"]["value"] == 8.0
    assert response.payload["summary"]["pm25"]["mean"] == 8.0


###############################################################################
def test_openaq_provider_requires_key() -> None:
    with pytest.raises(ProviderAuthError):
        run_async_in_thread(
            OpenAQProvider(service=_OpenAQService()).fetch(  # type: ignore[arg-type]
                ProviderRequest(capability_id="openaq_air_quality")
            )
        )


###############################################################################
def test_openaq_provider_filters_pollutants() -> None:
    response = run_async_in_thread(
        OpenAQProvider(api_key="openaq-test", service=_OpenAQService()).fetch(  # type: ignore[arg-type]
            ProviderRequest(
                capability_id="openaq_air_quality",
                params={"latitude": 41.9, "longitude": 12.5, "pollutants": "pm25"},
            )
        )
    )

    assert response.payload["pollutants"] == ["pm25"]
    assert set(response.payload["summary"]) == {"pm25"}
    assert set(response.payload["features"][0]["measurements"]) == {"pm25"}


###############################################################################
def test_openaq_provider_returns_empty_bbox_result() -> None:

    ###############################################################################
    class _EmptyOpenAQService(_OpenAQService):
        # -------------------------------------------------------------------------
        async def get_nearby_measurements(
            self, *, lat: float, lon: float, radius_m: float
        ):
            self.calls.append({"lat": lat, "lon": lon, "radius_m": radius_m})
            return {"locations": [], "summary": {}, "attribution": "OpenAQ"}

    response = run_async_in_thread(
        OpenAQProvider(api_key="openaq-test", service=_EmptyOpenAQService()).fetch(  # type: ignore[arg-type]
            ProviderRequest(
                capability_id="openaq_air_quality",
                bbox=(12.0, 41.0, 13.0, 42.0),
            )
        )
    )

    assert response.payload["features"] == []
    assert response.payload["summary"] == {}


###############################################################################
def test_openaq_provider_uses_cache_and_stale_fallback() -> None:

    ###############################################################################
    class _FailingOpenAQService(_OpenAQService):
        # -------------------------------------------------------------------------
        async def get_nearby_measurements(
            self, *, lat: float, lon: float, radius_m: float
        ):
            self.calls.append({"lat": lat, "lon": lon, "radius_m": radius_m})
            raise ValueError("malformed")

    clock = 0.0

    def now() -> float:
        return clock

    service = _OpenAQService()
    provider = OpenAQProvider(
        api_key="openaq-test",
        service=service,  # type: ignore[arg-type]
        cache=GeospatialCache(clock=now),
        cache_ttl_seconds=1,
        stale_while_revalidate_seconds=10,
    )
    request = ProviderRequest(
        capability_id="openaq_air_quality",
        params={"latitude": 41.9, "longitude": 12.5},
    )

    first = run_async_in_thread(provider.fetch(request))
    second = run_async_in_thread(provider.fetch(request))
    clock = 2.0
    provider.service = _FailingOpenAQService()  # type: ignore[assignment]
    stale = run_async_in_thread(provider.fetch(request))

    assert first.payload == second.payload
    assert len(service.calls) == 1
    assert stale.stale is True
    assert stale.payload["features"][0]["name"] == "Station"
    assert stale.warnings


###############################################################################
@pytest.mark.parametrize(
    ("annual", "error"),
    [
        ("1123.93", None),
        ("0", None),
        ("null", ProviderMalformedPayloadError),
        ("-1", ProviderMalformedPayloadError),
        ("true", ProviderMalformedPayloadError),
        (None, ProviderUnavailableError),
    ],
)
def test_pvgis_requires_valid_annual_production(
    monkeypatch: pytest.MonkeyPatch, annual: str | None, error: type[Exception] | None
) -> None:
    def fetch(*args: object, **kwargs: object) -> BytesIO:
        if annual is None:
            raise TimeoutError
        payload = (
            '{"inputs":{"mounting_system":{"fixed":{"slope":{"value":0,"optimal":false}}}},'
            '"outputs":{"monthly":{"fixed":[{"E_m":42}]},'
            '"totals":{"fixed":{"E_y":' + annual + "}}}}"
        )
        return BytesIO(payload.encode())

    monkeypatch.setattr("server.services.geospatial.pvgis.urlopen", fetch)
    request = ProviderRequest(
        capability_id="pvgis_solar", params={"latitude": 45.46, "longitude": 9.19}
    )
    provider = PVGISProvider()
    if error:
        with pytest.raises(error):
            run_async_in_thread(provider.fetch(request))
    else:
        response = run_async_in_thread(provider.fetch(request))
        assert annual is not None
        assert response.payload["yearlyKwhPerKwpEstimate"] == float(annual)
        assert _response_summary(response)["solar_potential"]["assumptions"] == {
            "system_loss_percent": 14,
            "fixed_tilt_degrees": 0,
            "tilt_optimized": False,
        }


###############################################################################
def test_pvgis_provider_returns_metadata_only_analysis() -> None:
    provider = PVGISProvider(service=_PVGISService())  # type: ignore[arg-type]

    response = run_async_in_thread(
        provider.fetch(
            ProviderRequest(
                capability_id="pvgis_solar",
                params={"latitude": 41.9, "longitude": 12.5},
            )
        )
    )

    assert response.payload["renderingMode"] == "metadata-only"
    assert response.payload["yearlyKwhPerKwpEstimate"] == 1234.5
    assert response.result_type == "metadata"
    assert response.result_status == "ok"


###############################################################################
def test_tomtom_requires_keys_before_emitting_urls() -> None:
    with pytest.raises(ProviderAuthError):
        run_async_in_thread(
            TomTomProvider().fetch(ProviderRequest(capability_id="tomtom_traffic_flow"))
        )


###############################################################################
def test_tomtom_provider_normalizes_live_incidents() -> None:
    calls: list[str] = []

    async def fetcher(url: str, headers: dict[str, str] | None = None):
        calls.append(url)
        return {
            "incidents": [
                {
                    "type": "Feature",
                    "geometry": {
                        "type": "LineString",
                        "coordinates": [[12.5, 41.9], [12.6, 42.0]],
                    },
                    "properties": {
                        "id": "incident-1",
                        "iconCategory": 6,
                        "magnitudeOfDelay": 2,
                        "events": [{"description": "Lane closed"}],
                        "roadNumbers": ["A1"],
                        "delay": 120,
                    },
                }
            ]
        }

    response = run_async_in_thread(
        TomTomProvider(api_key="tomtom-test", fetcher=fetcher).fetch(
            ProviderRequest(
                capability_id="tomtom_traffic_incidents",
                bbox=(12.0, 41.0, 13.0, 42.0),
            )
        )
    )

    assert "key=tomtom-test" in calls[0]
    assert "bbox=12.0%2C41.0%2C13.0%2C42.0" in calls[0]
    assert response.payload["renderingMode"] == "clustered-points"
    assert response.payload["features"][0]["name"] == "Lane closed"
    assert response.payload["features"][0]["metadata"]["roadNumbers"] == ["A1"]


###############################################################################
def test_tomtom_provider_emits_proxy_tile_payload_without_secret() -> None:
    response = run_async_in_thread(
        TomTomProvider(api_key="tomtom-test").fetch(
            ProviderRequest(capability_id="tomtom_traffic_flow")
        )
    )

    assert response.payload["tileUrl"] == (
        "/api/geospatial/proxy/tomtom/traffic-flow/{z}/{x}/{y}.png"
    )
    assert response.payload["credentialPolicy"] == "server-side-only"
    assert "tomtom-test" not in str(response.payload)


###############################################################################
def test_provider_registry_ignores_environment_keys_for_gated_adapters(
    monkeypatch,
) -> None:
    monkeypatch.setenv("TOMTOM_API_KEY", "tomtom-test")
    registry = ProviderRegistry()

    assert getattr(registry.get("tomtom"), "api_key") == ""
    with pytest.raises(ProviderAuthError, match="API key is required"):
        run_async_in_thread(
            registry.fetch(
                "tomtom", ProviderRequest(capability_id="tomtom_traffic_flow")
            )
        )


###############################################################################
def test_nasa_gibs_provider_returns_wms_descriptor() -> None:
    response = run_async_in_thread(
        NASAGIBSProvider(fetcher=_gibs_capabilities_fetcher).fetch(
            ProviderRequest(
                capability_id="VIIRS_SNPP_CorrectedReflectance_TrueColor",
                params={"crs": "EPSG:4326", "time": "2026-05-10"},
            )
        )
    )

    assert response.payload["layer"]["rendering_mode"] == "wmts"
    assert response.payload["render"]["rendering_mode"] == "wmts"
    assert (
        response.payload["render"]["tile_matrix_set"] == "GoogleMapsCompatible_Level9"
    )
    assert response.attribution


###############################################################################
@pytest.mark.parametrize(
    ("day", "satisfied"),
    [
        (datetime(2026, 5, 4, tzinfo=UTC), True),
        (datetime(2026, 5, 11, tzinfo=UTC), False),
    ],
)
def test_nasa_gibs_provider_reports_whether_the_dated_layer_covers_the_day(
    day: datetime, satisfied: bool
) -> None:
    response = run_async_in_thread(
        NASAGIBSProvider(fetcher=_gibs_capabilities_fetcher).fetch(
            ProviderRequest(
                capability_id="VIIRS_SNPP_CorrectedReflectance_TrueColor", time=day
            )
        )
    )

    assert response.coverage is not None
    assert response.coverage["temporal_scope_satisfied"] is satisfied
    assert response.coverage["latest_available_date"] == "2026-05-10"
    assert bool(response.warnings) is (not satisfied)
    assert response.result_status == ("ok" if satisfied else "valid_empty")


###############################################################################
def test_nasa_gibs_provider_says_a_date_cannot_apply_to_a_layer_without_dates() -> None:
    async def fetcher(url: str, headers: dict[str, str] | None = None):
        del headers
        xml = GIBS_WMTS_XML if "wmts" in url else GIBS_WMS_XML
        return re.sub(
            r"<Dimension>.*?</Dimension>|<Dimension .*?</Dimension>",
            "",
            xml,
            flags=re.S,
        )

    response = run_async_in_thread(
        NASAGIBSProvider(fetcher=fetcher).fetch(
            ProviderRequest(
                capability_id="VIIRS_SNPP_CorrectedReflectance_TrueColor",
                time=datetime(2026, 5, 11, tzinfo=UTC),
            )
        )
    )

    assert response.coverage == {"temporal_scope_satisfied": False}
    assert response.result_status == "ok"
    assert "without dates" in " ".join(response.warnings)


###############################################################################
@pytest.mark.parametrize(
    ("layer_id", "extent", "today", "days_behind"),
    [
        # A daily layer that stopped publishing weeks ago is not current.
        ("VIIRS_True", "2026-07-16/2026-11-02/P1D", date(2026, 11, 27), 25),
        # Near-real-time daily lag is normal.
        ("VIIRS_True", "2026-07-16/2026-11-02/P1D", date(2026, 11, 4), None),
        # Multi-day products are legitimately older.
        ("VIIRS_True", "2026-01-01/2026-11-02/P8D", date(2026, 11, 27), None),
        # A rolling composite is published daily and may lag by its period too.
        ("NDVI_8Day", "2026-07-16/2026-11-02/P1D", date(2026, 11, 3), None),
        ("NDVI_8Day", "2026-07-16/2026-11-02/P1D", date(2026, 11, 13), None),
        ("NDVI_8Day", "2026-07-16/2026-11-02/P1D", date(2026, 11, 30), 28),
    ],
)
def test_nasa_gibs_undated_request_flags_a_daily_layer_that_stopped(
    layer_id: str, extent: str, today: date, days_behind: int | None
) -> None:
    from server.contracts.geospatial import GeospatialProviderLayerDescriptor

    layer = GeospatialProviderLayerDescriptor(
        provider="gibs",
        layer_id=layer_id,
        title="VIIRS",
        rendering_mode="wmts",
        source_protocol="WMTS",
        data_format="image/jpeg",
        geometry_type="raster-grid",
        time_extent=extent,
        default_time="2026-11-02",
    )

    coverage = NASAGIBSProvider._staleness(layer, today)  # pyright: ignore[reportPrivateUsage]

    if days_behind is None:
        assert coverage is None
    else:
        assert coverage == {
            "time": today.isoformat(),
            "temporal_scope_satisfied": False,
            "latest_available_date": "2026-11-02",
            "days_behind": days_behind,
        }


###############################################################################
def test_nasa_gibs_undated_request_reports_the_day_it_shows() -> None:
    response = run_async_in_thread(
        NASAGIBSProvider(fetcher=_gibs_capabilities_fetcher).fetch(
            ProviderRequest(capability_id="VIIRS_SNPP_CorrectedReflectance_TrueColor")
        )
    )

    assert response.observation_time == "2026-05-10"


###############################################################################
def test_arcgis_rest_provider_builds_geojson_query_url() -> None:
    response = run_async_in_thread(
        ArcGISRestProvider().fetch(
            ProviderRequest(
                capability_id="arcgis_layer",
                bbox=(-1.0, 2.0, 3.0, 4.0),
                params={"service_url": "https://example.test/FeatureServer/0/query"},
            )
        )
    )

    assert response.payload["renderingMode"] == "geojson"
    assert "f=geojson" in response.payload["featuresUrl"]
    assert "geometry=-1.0%2C2.0%2C3.0%2C4.0" in response.payload["featuresUrl"]


###############################################################################
def test_census_provider_selects_demographic_choropleth() -> None:
    response = run_async_in_thread(
        CensusProvider().fetch(
            ProviderRequest(
                capability_id="census_acs_demographic_joins",
                bbox=(-78.0, 38.0, -77.0, 39.0),
            )
        )
    )

    assert response.provider_id == "census"
    assert response.payload["renderingMode"] == "choropleth"
    assert response.payload["status"] == "server-side-only"
    assert "featuresUrl" not in response.payload


###############################################################################
def test_census_cartographic_query_caps_records_and_generalizes_to_bbox_span() -> None:
    response = run_async_in_thread(
        CensusProvider().fetch(
            ProviderRequest(
                capability_id="census_cartographic_boundaries",
                bbox=(-87.94, 41.64, -87.52, 42.02),
            )
        )
    )

    url = response.payload["featuresUrl"]
    assert "resultRecordCount=2000" in url
    assert "maxAllowableOffset=0.000420" in url


def test_census_county_filter_selects_bounded_counties_instead_of_tracts() -> None:
    async def fetcher(url: str, headers: dict[str, str] | None = None):
        assert "State_County/MapServer/1/query" in url
        assert "geometry=-74.1%2C40.6%2C-73.7%2C40.9" in url
        return {"type": "FeatureCollection", "features": []}

    provider = CensusProvider(fetcher=fetcher)
    params = {"live": True, "filters": {"geography": "county"}}
    response = run_async_in_thread(
        provider.fetch(
            ProviderRequest(
                capability_id="census_cartographic_boundaries",
                bbox=(-74.1, 40.6, -73.7, 40.9),
                params=params,
            )
        )
    )
    assert response.applied_filters == ["geography"]
    with pytest.raises(ProviderInvalidQueryError, match="bounded area"):
        run_async_in_thread(
            provider.fetch(
                ProviderRequest(
                    capability_id="census_cartographic_boundaries", params=params
                )
            )
        )


def test_census_boundary_response_discloses_record_cap_without_provider_flag() -> None:
    async def fetcher(url: str, headers: dict[str, str] | None = None):
        return {"type": "FeatureCollection", "features": [{"type": "Feature"}] * 2000}

    response = run_async_in_thread(
        CensusProvider(fetcher=fetcher).fetch(
            ProviderRequest(
                capability_id="census_cartographic_boundaries",
                bbox=(-74.1, 40.6, -73.7, 40.9),
                params={"live": True},
            )
        )
    )

    assert response.payload["totalResults"] == 2000
    assert response.result_status == "partial"
    assert response.coverage == {"truncated": True}
    assert response.partial
    assert response.warnings


###############################################################################
def test_windy_webcams_live_fetch_normalizes_camera_metadata() -> None:
    calls: list[tuple[str, dict[str, str] | None]] = []

    async def fetcher(url: str, headers: dict[str, str] | None = None):
        calls.append((url, headers))
        return {
            "webcams": [
                {
                    "webcamId": "cam-1",
                    "title": "Pass view",
                    "location": {"latitude": 45.1, "longitude": 7.2},
                    "images": {"current": {"url": "https://example.test/preview.jpg"}},
                    "urls": {"detail": "https://example.test/cam"},
                    "player": {"day": {"url": "https://example.test/player"}},
                }
            ]
        }

    response = run_async_in_thread(
        WindyWebcamsProvider(api_key="windy-test", fetcher=fetcher).fetch(
            ProviderRequest(
                capability_id="windy_webcams",
                bbox=(7.0, 45.0, 7.5, 45.5),
                params={"live": True},
            )
        )
    )

    assert calls[0][1] == {"x-windy-api-key": "windy-test"}
    assert "bbox=45.5,7.5,45.0,7.0" in calls[0][0]
    assert response.payload["renderingMode"] == "camera-points"
    assert response.payload["features"][0]["preview_image_url"].endswith("preview.jpg")
    assert response.payload["features"][0]["embedding_allowed"] is False


###############################################################################
def test_windy_webcams_requires_key() -> None:
    with pytest.raises(ProviderAuthError):
        run_async_in_thread(
            WindyWebcamsProvider().fetch(
                ProviderRequest(capability_id="windy_webcams", params={"live": True})
            )
        )


###############################################################################
def test_windy_webcams_omits_expired_preview_and_detects_stale_camera() -> None:
    async def fetcher(url: str, headers: dict[str, str] | None = None):
        return {
            "webcams": [
                {
                    "webcamId": "cam-1",
                    "title": "Old pass view",
                    "location": {"latitude": 45.1, "longitude": 7.2},
                    "images": {
                        "current": {
                            "url": "https://example.test/expired.jpg",
                            "expiresAt": "2000-01-01T00:00:00Z",
                        }
                    },
                    "urls": {"detail": "https://example.test/cam"},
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
    assert feature["preview_image_url"] is None
    assert feature["stale"] is True
    assert feature["metadata"]["preview_expired"] is True


###############################################################################
def test_windy_webcams_embeds_only_when_explicitly_allowed() -> None:
    async def fetcher(url: str, headers: dict[str, str] | None = None):
        return {
            "webcams": [
                {
                    "webcamId": "cam-1",
                    "title": "Embeddable pass view",
                    "location": {"latitude": 45.1, "longitude": 7.2},
                    "urls": {"detail": "https://example.test/cam"},
                    "player": {
                        "embeddingAllowed": True,
                        "day": {"url": "https://example.test/player"},
                    },
                },
                {
                    "webcamId": "cam-2",
                    "title": "Official link only",
                    "location": {"latitude": 45.2, "longitude": 7.3},
                    "urls": {"detail": "https://example.test/cam-2"},
                    "player": {"day": {"url": "https://example.test/player-2"}},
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
    assert allowed["embed_url"] == "https://example.test/player"
    assert denied["embedding_allowed"] is False
    assert denied["embed_url"] is None


###############################################################################
@pytest.mark.parametrize(
    ("provider", "capability_id", "field"),
    [
        (TomTomProvider, "tomtom_traffic_incidents", "incidents"),
        (WindyWebcamsProvider, "windy_webcams", "webcams"),
    ],
)
def test_an_empty_list_is_an_empty_result_but_a_missing_one_is_a_fault(
    provider, capability_id: str, field: str
) -> None:
    def fetch(answer: object):  # noqa: ANN202
        async def fetcher(url: str, headers: dict[str, str] | None = None):
            return answer

        return run_async_in_thread(
            provider(api_key="test", fetcher=fetcher).fetch(
                ProviderRequest(
                    capability_id=capability_id,
                    bbox=(12.0, 41.0, 13.0, 42.0),
                    params={"live": True},
                )
            )
        )

    assert fetch({field: []}).result_status == "valid_empty"
    with pytest.raises(ProviderMalformedPayloadError):
        fetch({"error": "internal"})


###############################################################################
def test_windy_webcams_never_answers_for_another_area_after_a_failure() -> None:
    down = False

    async def fetcher(url: str, headers: dict[str, str] | None = None):
        if down:
            raise ProviderUnavailableError("network down")
        return {
            "total": 80,
            "webcams": [{"id": "a", "latitude": 45.1, "longitude": 7.2}],
        }

    provider = WindyWebcamsProvider(api_key="test", fetcher=fetcher)

    def fetch(bbox: tuple[float, float, float, float]):  # noqa: ANN202
        return run_async_in_thread(
            provider.fetch(
                ProviderRequest(
                    capability_id="windy_webcams", bbox=bbox, params={"live": True}
                )
            )
        )

    turin = (7.0, 45.0, 7.5, 45.5)
    assert fetch(turin).partial is True
    down = True
    assert fetch(turin).stale is True
    with pytest.raises(ProviderUnavailableError):
        fetch((12.0, 41.0, 13.0, 42.0))


###############################################################################
def test_windy_webcams_returns_stale_cache_after_live_failure() -> None:
    async def first_fetcher(url: str, headers: dict[str, str] | None = None):
        return {
            "webcams": [
                {
                    "id": "cam-1",
                    "name": "Cached camera",
                    "latitude": 45.1,
                    "longitude": 7.2,
                    "url": "https://example.test/cam",
                }
            ]
        }

    provider = WindyWebcamsProvider(api_key="windy-test", fetcher=first_fetcher)
    run_async_in_thread(
        provider.fetch(
            ProviderRequest(capability_id="windy_webcams", params={"live": True})
        )
    )

    async def failing_fetcher(url: str, headers: dict[str, str] | None = None):
        raise RuntimeError("network down")

    provider.fetcher = failing_fetcher
    stale = run_async_in_thread(
        provider.fetch(
            ProviderRequest(capability_id="windy_webcams", params={"live": True})
        )
    )

    assert stale.stale is True
    assert stale.payload["features"][0]["name"] == "Cached camera"
    assert stale.warnings


# --- test_geospatial_optional_provider_adapters.py ---


###############################################################################
def test_opentripmap_requires_key_and_builds_tourism_url() -> None:
    with pytest.raises(ProviderAuthError):
        run_async_in_thread(
            OpenTripMapProvider().fetch(
                ProviderRequest(
                    capability_id="opentripmap_tourism_pois",
                    params={"latitude": 41.9, "longitude": 12.5},
                )
            )
        )

    response = run_async_in_thread(
        OpenTripMapProvider(api_key="tourism-key").fetch(
            ProviderRequest(
                capability_id="opentripmap_tourism_pois",
                params={"latitude": 41.9, "longitude": 12.5, "kinds": "museums"},
            )
        )
    )
    assert response.payload["renderingMode"] == "clustered-points"
    assert response.payload["status"] == "server-side-only"
    assert "tourism-key" not in str(response.payload)


###############################################################################
def test_openchargemap_supports_optional_key() -> None:
    response = run_async_in_thread(
        OpenChargeMapProvider(api_key="charge-key").fetch(
            ProviderRequest(
                capability_id="openchargemap_ev_charging",
                params={"latitude": 41.9, "longitude": 12.5},
            )
        )
    )
    keyed = run_async_in_thread(
        OpenChargeMapProvider(api_key="charge-key").fetch(
            ProviderRequest(
                capability_id="openchargemap_ev_charging",
                params={"latitude": 41.9, "longitude": 12.5},
            )
        )
    )

    assert response.payload["status"] == "server-side-only"
    assert keyed.payload["status"] == "server-side-only"
    assert "charge-key" not in str(response.payload)
    assert "charge-key" not in str(keyed.payload)


###############################################################################
def test_ourairports_returns_source_ready_descriptor() -> None:
    response = run_async_in_thread(
        OurAirportsProvider().fetch(
            ProviderRequest(capability_id="ourairports_airports")
        )
    )

    assert response.payload["status"] == "source-ready"
    assert response.payload["downloadUrl"].endswith("airports.csv")


###############################################################################
def test_opentripmap_live_fetch_normalizes_geojson() -> None:
    async def fetcher(url, headers):
        assert "api.opentripmap.com" in url
        assert headers is None
        return {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "properties": {"xid": "x1", "name": "Museum", "kinds": "museums"},
                    "geometry": {"type": "Point", "coordinates": [12.5, 41.9]},
                }
            ],
        }

    response = run_async_in_thread(
        OpenTripMapProvider(api_key="tourism-key", fetcher=fetcher).fetch(
            ProviderRequest(
                capability_id="opentripmap_tourism_pois",
                params={"latitude": 41.9, "longitude": 12.5, "live": True},
            )
        )
    )

    assert response.payload["featureCount"] == 1
    assert response.payload["features"][0]["category"] == "tourism"


###############################################################################
def test_openchargemap_live_fetch_handles_empty_payload() -> None:
    async def fetcher(url, headers):
        assert "api.openchargemap.io" in url
        assert headers is None
        return []

    response = run_async_in_thread(
        OpenChargeMapProvider(api_key="charge-key", fetcher=fetcher).fetch(
            ProviderRequest(
                capability_id="openchargemap_ev_charging",
                params={"latitude": 41.9, "longitude": 12.5, "live": True},
            )
        )
    )

    assert response.payload["features"] == []
    assert response.payload["featureCount"] == 0


###############################################################################
def test_optional_live_provider_malformed_payload_fails_cleanly() -> None:
    async def fetcher(url, headers):
        return "not-json-shape"

    with pytest.raises(ProviderUnavailableError):
        run_async_in_thread(
            OpenChargeMapProvider(api_key="charge-key", fetcher=fetcher).fetch(
                ProviderRequest(
                    capability_id="openchargemap_ev_charging",
                    params={"latitude": 41.9, "longitude": 12.5, "live": True},
                )
            )
        )


###############################################################################
def test_optional_live_provider_uses_stale_cache_on_failure() -> None:
    calls = 0

    async def fetcher(url, headers):
        nonlocal calls
        calls += 1
        if calls == 1:
            return []
        raise ProviderUnavailableError("timeout")

    clock = {"now": 0.0}
    cache = GeospatialCache(clock=lambda: clock["now"])
    provider = OpenChargeMapProvider(api_key="charge-key", fetcher=fetcher, cache=cache)
    request = ProviderRequest(
        capability_id="openchargemap_ev_charging",
        params={"latitude": 41.9, "longitude": 12.5, "live": True},
    )
    first = run_async_in_thread(provider.fetch(request))
    clock["now"] = 901.0
    second = run_async_in_thread(provider.fetch(request))

    assert first.stale is False
    assert second.stale is True
    assert "stale cached" in second.warnings[0]


###############################################################################
def test_tomtom_incident_point_lies_inside_the_requested_bbox() -> None:
    bbox = (12.0, 41.0, 13.0, 42.0)

    async def fetcher(url, headers):
        return {
            "incidents": [
                {
                    # Starts north of the bbox and runs into it.
                    "geometry": {
                        "type": "LineString",
                        "coordinates": [[12.6, 42.2], [12.6, 41.9], [12.6, 41.8]],
                    },
                    "properties": {"id": "entering"},
                },
                {
                    # Crosses the bbox with no vertex inside it.
                    "geometry": {
                        "type": "LineString",
                        "coordinates": [[11.5, 41.5], [13.5, 41.5]],
                    },
                    "properties": {"id": "crossing"},
                },
            ]
        }

    response = run_async_in_thread(
        TomTomProvider(api_key="traffic-key", fetcher=fetcher).fetch(
            ProviderRequest(capability_id="tomtom_traffic_incidents", bbox=bbox)
        )
    )

    features = response.payload["features"]
    assert [feature["id"] for feature in features] == ["entering", "crossing"]
    assert (features[0]["longitude"], features[0]["latitude"]) == (12.6, 41.9)
    assert all(
        bbox[0] <= feature["longitude"] <= bbox[2]
        and bbox[1] <= feature["latitude"] <= bbox[3]
        for feature in features
    )


###############################################################################
def test_tomtom_flow_descriptor_is_renderable_raster_evidence() -> None:
    response = run_async_in_thread(
        TomTomProvider(api_key="traffic-key").fetch(
            ProviderRequest(
                capability_id="tomtom_traffic_flow",
                bbox=(12.0, 41.0, 13.0, 42.0),
            )
        )
    )

    assert response.result_type == "raster"
    assert response.payload["tileUrl"].startswith("/api/geospatial/proxy/tomtom/")
    assert "traffic-key" not in str(response.payload)
    assert _response_summary(response)["map_eligibility"] == "renderable"
    # The proxy serves TomTom's documented single-style flow tile path.
    assert build_tomtom_tile_url(12, 2190, 1520, "k") == (
        "https://api.tomtom.com/traffic/map/4/tile/flow/absolute/12/2190/1520.png?key=k"
    )


# --- test_geospatial_provider_contracts.py ---


###############################################################################
class _LeakyPayloadProvider:
    provider_id = "leaky_payload"

    # -------------------------------------------------------------------------
    async def fetch(self, request: ProviderRequest) -> ProviderResponse:
        return ProviderResponse(
            capability_id=request.capability_id,
            provider_id=self.provider_id,
            payload={"api_key": "should-not-leak", "value": 1},
            attribution=["Example Attribution"],
        )


###############################################################################
def test_provider_registry_redacts_credentials_from_responses() -> None:
    registry = ProviderRegistry(providers=[_LeakyPayloadProvider()])

    response = run_async_in_thread(
        registry.fetch("leaky_payload", ProviderRequest(capability_id="sample"))
    )

    assert response.payload == {"api_key": "<redacted>", "value": 1}
    assert response.attribution == ["Example Attribution"]


###############################################################################
def test_safe_request_params_redacts_credentials() -> None:
    params = safe_request_params(
        {"token": "abc", "authorization": "Bearer abc", "category": "parks"}
    )

    assert params == {
        "authorization": "<redacted>",
        "category": "parks",
        "token": "<redacted>",
    }


###############################################################################
def test_response_redaction_preserves_map_url_template_tokens() -> None:
    response = response_without_credentials(
        ProviderResponse(
            capability_id="fema_nfhl_flood_zones",
            provider_id="fema",
            payload={
                "tileUrl": (
                    "https://hazards.example/export?bbox={bbox-epsg-3857}&format=png32"
                )
            },
        )
    )

    assert response.payload["tileUrl"] == (
        "https://hazards.example/export?bbox={bbox-epsg-3857}&format=png32"
    )


###############################################################################
def test_response_redaction_keeps_the_filters_the_source_applied() -> None:
    # Live 2026-12-06: the redacted copy dropped applied_filters, so every
    # honoured filter was reported as not applied.
    response = response_without_credentials(
        ProviderResponse(
            capability_id="usgs_earthquakes",
            provider_id="usgs",
            payload={},
            applied_filters=["min_magnitude"],
        )
    )

    assert response.applied_filters == ["min_magnitude"]


###############################################################################
def test_nominatim_provider_geocodes_live_contract_payload() -> None:
    async def fetcher(url: str, headers: dict[str, str] | None = None):
        assert "q=Rome" in url
        assert headers and "User-Agent" in headers
        return [
            {
                "place_id": 1,
                "display_name": "Rome, Roma Capitale, Lazio, Italy",
                "lat": "41.8933",
                "lon": "12.4829",
                "type": "city",
            }
        ]

    response = run_async_in_thread(
        NominatimProvider(fetcher=fetcher).fetch(
            ProviderRequest(
                capability_id="location_to_coordinates",
                params={"query": "Rome"},
            )
        )
    )

    assert response.result_type == "metadata"
    assert response.payload["resultCount"] == 1
    assert response.payload["results"][0]["latitude"] == 41.8933


def test_nominatim_provider_reuses_fresh_geocode_results() -> None:
    calls = 0

    async def fetcher(url: str, headers: dict[str, str] | None = None):
        nonlocal calls
        calls += 1
        return []

    async def repeat_query() -> None:
        provider = NominatimProvider(fetcher=fetcher)
        request = ProviderRequest(
            capability_id="location_to_coordinates", params={"query": "Rome"}
        )
        first = await provider.fetch(request)
        repeated = await provider.fetch(request)

        assert repeated.payload == first.payload
        assert repeated.attribution == first.attribution
        assert not repeated.stale
        assert repeated.result_status == first.result_status == "valid_empty"
        assert repeated.payload["resultCount"] == 0
        assert calls == 1

    run_async_in_thread(repeat_query())


###############################################################################
def test_mobility_database_provider_searches_local_snapshot(tmp_path) -> None:
    catalog = tmp_path / "feeds.csv"
    catalog.write_text(
        "mdb_source_id,provider,name,urls.latest,urls.license,urls.authentication_type\n"
        "f-test,Example Transit,Example Transit,https://agency.example/gtfs.zip,https://agency.example/license,1\n",
        encoding="utf-8",
    )
    response = run_async_in_thread(
        MobilityDatabaseProvider(catalog_path=catalog).fetch(
            ProviderRequest(
                capability_id="mobility_database_feeds", params={"query": "Example"}
            )
        )
    )

    assert response.result_type == "metadata"
    assert response.payload["feedCount"] == 1
    assert response.payload["feeds"][0]["staticFeedUrl"].endswith("gtfs.zip")
    assert response.payload["feeds"][0]["authentication"]["required"] is True
    bounded = run_async_in_thread(
        MobilityDatabaseProvider(catalog_path=catalog).fetch(
            ProviderRequest(
                capability_id="mobility_database_feeds",
                bbox=(12.2, 41.6, 12.9, 42.2),
            )
        )
    )
    assert bounded.result_status == "valid_empty"
    assert bounded.payload["feeds"] == []


###############################################################################
def test_mobility_database_default_cache_uses_canonical_cache_root(
    monkeypatch, tmp_path
) -> None:
    cache_root = tmp_path / "canonical-cache"
    monkeypatch.setenv("AEGIS_CACHE_ROOT", str(cache_root))
    monkeypatch.delenv("AEGIS_MOBILITY_DATABASE_CATALOG_PATH", raising=False)

    provider = MobilityDatabaseProvider()

    assert provider.catalog_path == cache_root / "mobility-database" / "feeds_v2.csv"


# --- test_geospatial_provider_hardening.py ---


###############################################################################
def test_shared_http_rejects_redirects_and_limits_response_bytes(monkeypatch) -> None:

    ###############################################################################
    class _Response:
        status_code = 200
        headers = {"content-length": "4"}

        # -------------------------------------------------------------------------
        async def __aenter__(self):
            return self

        # -------------------------------------------------------------------------
        async def __aexit__(self, *args):
            return None

        # -------------------------------------------------------------------------
        async def aiter_bytes(self):
            yield b"1234"

    ###############################################################################
    class _Client:
        # -------------------------------------------------------------------------
        def stream(self, *args, **kwargs):
            return _Response()

    monkeypatch.setattr(provider_http, "_ASYNC_HTTP_CLIENT", _Client())
    with pytest.raises(ProviderUnavailableError, match="size limit"):
        run_async_in_thread(
            provider_http.fetch_bytes_url("https://example.test/data", max_bytes=3)
        )

    with pytest.raises(ProviderUnavailableError, match="redirect"):
        provider_http._raise_for_status(
            httpx.Response(302, headers={"location": "/next"})
        )


###############################################################################
def test_shared_http_uses_scoped_remaining_timeout(monkeypatch) -> None:
    timeouts: list[float | None] = []

    ###############################################################################
    class _Response:
        status_code = 200
        headers = {"content-length": "2"}

        # -------------------------------------------------------------------------
        async def __aenter__(self):
            return self

        # -------------------------------------------------------------------------
        async def __aexit__(self, *args):
            return None

        # -------------------------------------------------------------------------
        async def aiter_bytes(self):
            yield b"ok"

    ###############################################################################
    class _Client:
        # -------------------------------------------------------------------------
        def stream(self, *args, **kwargs):
            timeouts.append(kwargs.get("timeout"))
            return _Response()

    async def _fetch() -> bytes:
        with provider_http.request_timeout_scope(0.37):
            return await provider_http.fetch_bytes_url("https://example.test/data")

    monkeypatch.setattr(provider_http, "_ASYNC_HTTP_CLIENT", _Client())
    assert run_async_in_thread(_fetch()) == b"ok"
    assert timeouts == [pytest.approx(0.37)]


###############################################################################
def test_shared_http_preserves_retry_after_without_exposing_headers() -> None:
    with pytest.raises(ProviderRateLimitError) as error:
        provider_http._raise_for_status(
            httpx.Response(429, headers={"retry-after": "7"})
        )

    assert error.value.retry_after_seconds == 7.0
    assert "retry-after" not in str(error.value).lower()


###############################################################################
def test_retry_after_accepts_delta_seconds_and_http_dates() -> None:
    future = format_datetime(datetime.now(UTC) + timedelta(seconds=120), usegmt=True)
    assert parse_retry_after("7") == 7.0
    assert parse_retry_after(future) == pytest.approx(120, abs=2)
    assert parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT") == 0.0
    assert parse_retry_after("soon") is None
    assert parse_retry_after("nan") is None


###############################################################################
def test_openaq_v3_joins_location_sensors_to_latest_measurements() -> None:
    calls: list[tuple[str, dict[str, str]]] = []

    def requester(url: str, headers: dict[str, str]):
        calls.append((url, headers))
        if "/locations/42/latest" in url:
            return {
                "results": [
                    {
                        "locationsId": 42,
                        "sensorsId": 9001,
                        "value": 8.5,
                        "datetime": {"utc": "2026-08-27T10:00:00Z"},
                        "coordinates": {"latitude": 41.9, "longitude": 12.5},
                    }
                ]
            }
        return {
            "results": [
                {
                    "id": 42,
                    "name": "Roma station",
                    "coordinates": {"latitude": 41.9, "longitude": 12.5},
                    "instruments": [
                        {
                            "sensors": [
                                {
                                    "id": 9001,
                                    "parameter": {"name": "pm2.5", "units": "µg/m³"},
                                }
                            ]
                        }
                    ],
                }
            ]
        }

    response = run_async_in_thread(
        OpenAQService(api_key="secret", requester=requester).get_nearby_measurements(
            41.9, 12.5, 5000
        )
    )

    assert response["locations"][0]["measurements"]["pm25"]["value"] == 8.5
    assert len(calls) == 2
    assert "order_by=id" in calls[0][0]
    assert "radius=5000" in calls[0][0]
    assert all("secret" not in url for url, _ in calls)
    assert all(headers["X-API-Key"] == "secret" for _, headers in calls)


###############################################################################
def test_openaq_request_failure_is_not_converted_to_empty_data() -> None:
    def requester(url: str, headers: dict[str, str]):
        raise OpenAQRequestError("OpenAQ request failed.")

    with pytest.raises(OpenAQRequestError):
        run_async_in_thread(
            OpenAQService(
                api_key="secret", requester=requester
            ).get_nearby_measurements(41.9, 12.5)
        )


###############################################################################
def test_noaa_coops_discovers_stations_and_requests_station_observations() -> None:
    calls: list[str] = []

    async def fetcher(url: str, headers=None):  # noqa: ANN001
        calls.append(url)
        if "stations.json" in url:
            return {
                "stations": [
                    {
                        "id": "9414290",
                        "name": "San Francisco",
                        "lat": 37.8,
                        "lng": -122.5,
                    }
                ]
            }
        query = parse_qs(urlsplit(url).query)
        assert query["station"] == ["9414290"]
        assert query["product"] == ["water_level"]
        assert query["datum"] == ["MLLW"]
        return {"data": [{"t": "2026-08-27 10:00", "v": "1.25"}]}

    response = run_async_in_thread(
        NOAAProvider(fetcher=fetcher).fetch(
            ProviderRequest(
                capability_id="noaa_coops_water_levels",
                bbox=(-123.0, 37.0, -122.0, 38.0),
                params={"live": True},
            )
        )
    )

    assert len(calls) == 2
    assert response.payload["features"][0]["id"] == "9414290"
    assert response.payload["features"][0]["value"] == 1.25


###############################################################################
def test_census_demographics_discovers_boundary_layer_and_joins_acs() -> None:
    calls: list[str] = []

    async def fetcher(url: str, headers=None):  # noqa: ANN001
        calls.append(url)
        if url.endswith("Tracts_Blocks/MapServer?f=json"):
            return {
                "layers": [
                    {"id": 3, "name": "ACS 2024", "subLayerIds": [4]},
                ]
            }
        if url.endswith("Tracts_Blocks/MapServer/3?f=json"):
            return {"layers": [{"id": 4, "name": "Census Tracts"}]}
        if "/MapServer/4/query" in url:
            assert "key=" not in url
            return {
                "type": "FeatureCollection",
                "exceededTransferLimit": True,
                "features": [
                    {
                        "type": "Feature",
                        "id": "tract-1",
                        "properties": {"GEOID": "06001400100"},
                        "geometry": {"type": "Polygon", "coordinates": []},
                    }
                ],
            }
        if "api.census.gov/data/2024/acs/acs5" in url:
            assert "in=tract" not in url
            assert "key=test-key" in url
            return [
                ["NAME", "B01003_001E", "state", "county", "tract"],
                ["Test tract", "1234", "06", "001", "400100"],
            ]
        raise AssertionError(f"Unexpected Census URL: {url}")

    response = run_async_in_thread(
        CensusProvider(fetcher=fetcher, api_key="test-key").fetch(
            ProviderRequest(
                capability_id="census_acs_demographic_joins",
                bbox=(-123.0, 37.0, -122.0, 38.0),
                params={"live": True, "vintage": "2024", "geography": "tract"},
            )
        )
    )

    feature = response.payload["features"][0]
    assert response.payload["boundaryLayerId"] == "4"
    assert response.payload["joinCount"] == 1
    assert feature["properties"]["population"] == 1234
    assert response.result_status == "partial"
    assert response.partial
    assert response.coverage == {"truncated": True}
    assert response.warnings
    assert any("api.census.gov/data/2024" in url for url in calls)


###############################################################################
def test_census_counties_use_flat_tigerweb_groups_and_state_scope() -> None:
    async def fetcher(url: str, headers=None):  # noqa: ANN001
        if url.endswith("State_County/MapServer?f=json"):
            return {
                "layers": [
                    {"id": 1, "name": "Counties"},
                    {"id": 17, "name": "ACS 2024", "subLayerIds": [19]},
                    {"id": 19, "name": "Counties", "parentLayerId": 17},
                ]
            }
        if "/MapServer/19/query" in url:
            return {
                "type": "FeatureCollection",
                "features": [{"type": "Feature", "properties": {"GEOID": "36061"}}],
            }
        assert "for=county%3A%2A" in url and "in=state%3A36" in url
        assert "in=county" not in url
        return [
            ["NAME", "B01003_001E", "state", "county"],
            ["New York", "5", "36", "061"],
        ]

    response = run_async_in_thread(
        CensusProvider(fetcher=fetcher, api_key="test-key").fetch(
            ProviderRequest(
                capability_id="census_acs_demographic_joins",
                bbox=(-74.02, 40.70, -74.01, 40.71),
                params={"live": True, "vintage": "2024"},
            )
        )
    )
    assert response.payload["joinCount"] == 1


###############################################################################
def test_local_open_data_requires_configured_source_id_and_preserves_geojson_mode() -> (
    None
):
    async def fetcher(url: str, headers=None):  # noqa: ANN001
        return {
            "type": "FeatureCollection",
            "features": [{"type": "Feature", "properties": {}, "geometry": None}],
        }

    provider = LocalOpenDataProvider(
        source_map={"local_parcels": "https://agency.example/parcels.json"},
        fetcher=fetcher,
    )
    with pytest.raises(ProviderInvalidQueryError):
        run_async_in_thread(
            provider.fetch(
                ProviderRequest(
                    capability_id="local_parcels",
                    params={"source_url": "https://attacker.example/metadata.json"},
                )
            )
        )

    response = run_async_in_thread(
        provider.fetch(ProviderRequest(capability_id="local_parcels"))
    )
    assert response.payload["renderingMode"] == "geojson"
    assert response.payload["sourceId"] == "local_parcels"

    async def broken_fetcher(url: str, headers=None):  # noqa: ANN001
        return {"error": "internal"}

    provider.fetcher = broken_fetcher
    with pytest.raises(ProviderMalformedPayloadError):
        run_async_in_thread(
            provider.fetch(ProviderRequest(capability_id="local_parcels"))
        )


###############################################################################
@pytest.mark.parametrize(
    ("provider_error", "expected_code"),
    [
        (ProviderAuthError("missing"), "provider_authentication"),
        (ProviderRateLimitError("limited"), "provider_rate_limit"),
        (ProviderInvalidQueryError("invalid"), "provider_invalid_query"),
        (ProviderMalformedPayloadError("malformed"), "provider_malformed_response"),
        (ProviderUnavailableError("unavailable"), "provider_unavailable"),
    ],
)
def test_native_tool_maps_provider_failures_to_canonical_codes(
    provider_error: Exception, expected_code: str
) -> None:
    service = object.__new__(CapabilityExecutionService)
    result = service._provider_failure(
        context=ToolExecutionContext(
            conversation_id="conversation-1",
            call_id="call-1",
        ),
        capability_id="provider-capability",
        provider_id="provider",
        started=time.perf_counter(),
        error=provider_error,
    )

    assert result.status == "failed"
    assert result.error is not None
    assert result.error.code == expected_code


###############################################################################
def test_ourairports_live_request_reports_no_records_instead_of_a_descriptor() -> None:
    with pytest.raises(ProviderUnsupportedError, match="no live airport records"):
        run_async_in_thread(
            OurAirportsProvider().fetch(
                ProviderRequest(
                    capability_id="ourairports_airports", params={"live": True}
                )
            )
        )

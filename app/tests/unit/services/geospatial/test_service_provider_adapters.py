from __future__ import annotations
import asyncio
import pytest
from urllib.parse import parse_qs, urlparse
from datetime import UTC, datetime, timedelta
import io
import json
from urllib.error import HTTPError
from server.services.geospatial import pvgis as pvgis_module
from server.services.geospatial.providers.eurostat import EurostatProvider
from server.services.geospatial.providers.nominatim import NominatimProvider
from server.services.geospatial.providers.pvgis import PVGISProvider
from server.services.geospatial.providers.soilgrids import SoilGridsProvider
from server.services.geospatial.providers.wikidata import _english, _point_in_time
from server.services.geospatial.providers.base import (
    ProviderInvalidQueryError,
    ProviderMalformedPayloadError,
    ProviderRequest,
    ProviderUnavailableError,
)
from server.services.geospatial.providers.gbif import GBIFProvider
from server.services.geospatial.openmeteo import OpenMeteoRequestError, OpenMeteoService
from server.services.geospatial.providers.openmeteo import OpenMeteoProvider
from tests.conftest import run_async_in_thread
from server.services.geospatial.overpass import OverpassService
from server.services.geospatial.providers.overpass import OverpassProvider

# --- test_gbif_provider.py ---


###############################################################################
def _provider_for_payload(
    payload: object,
) -> tuple[GBIFProvider, list[str]]:
    requested_urls: list[str] = []

    async def fetcher(url: str, _headers: dict[str, str] | None = None) -> object:
        requested_urls.append(url)
        return payload

    return GBIFProvider(fetcher=fetcher), requested_urls


###############################################################################
def test_gbif_provider_normalizes_occurrence_provenance() -> None:
    provider, requested_urls = _provider_for_payload(
        {
            "count": 2,
            "endOfRecords": True,
            "results": [
                {
                    "key": 123,
                    "scientificName": "Lynx lynx (Linnaeus, 1758)",
                    "species": "Lynx lynx",
                    "taxonKey": 2435240,
                    "decimalLatitude": 46.2,
                    "decimalLongitude": 8.8,
                    "eventDate": "2026-08-20T00:00:00",
                    "basisOfRecord": "HUMAN_OBSERVATION",
                    "datasetKey": "dataset-1",
                    "datasetTitle": "Alpine observations",
                    "coordinateUncertaintyInMeters": 50.0,
                    "issues": ["COORDINATE_ROUNDED"],
                    "license": "http://creativecommons.org/licenses/by/4.0/legalcode",
                },
                {
                    "key": 124,
                    "scientificName": "Invalid location",
                    "decimalLatitude": None,
                    "decimalLongitude": None,
                },
            ],
        }
    )
    response = asyncio.run(
        provider.fetch(
            ProviderRequest(
                capability_id="gbif_species_occurrences",
                bbox=(8.0, 46.0, 9.0, 47.0),
                params={
                    "limit": 100,
                    "taxonKey": 2435240,
                    "basisOfRecord": "HUMAN_OBSERVATION",
                },
            )
        )
    )

    assert response.result_status == "ok"
    assert response.result_type == "features"
    assert response.attribution == ["GBIF.org and contributing datasets"]
    assert response.payload["totalMatched"] == 2
    features = response.payload["features"]
    assert isinstance(features, list)
    assert len(features) == 1
    feature = features[0]
    assert feature["name"] == "Lynx lynx"
    assert feature["category"] == "species_occurrence"
    assert feature["url"] == "https://www.gbif.org/occurrence/123"
    assert feature["occurrenceUrl"] == "https://www.gbif.org/occurrence/123"
    assert feature["datasetUrl"] == "https://www.gbif.org/dataset/dataset-1"
    assert feature["metadata"]["basisOfRecord"] == "HUMAN_OBSERVATION"
    assert feature["metadata"]["datasetKey"] == "dataset-1"
    assert feature["metadata"]["occurrenceUrl"] == feature["occurrenceUrl"]
    assert feature["metadata"]["datasetUrl"] == feature["datasetUrl"]
    assert feature["metadata"]["coordinateUncertaintyInMeters"] == 50.0
    assert feature["metadata"]["issues"] == ["COORDINATE_ROUNDED"]
    assert feature["metadata"]["license"].startswith("http://creativecommons.org/")
    assert response.payload["provenance"] == {
        "citationRequired": True,
        "citationGuidanceUrl": "https://www.gbif.org/citation-guidelines",
        "downloadDoi": None,
    }
    assert response.warnings and "contributing datasets" in response.warnings[0]

    query = parse_qs(urlparse(requested_urls[0]).query)
    assert query["hasCoordinate"] == ["true"]
    assert query["limit"] == ["100"]
    assert query["taxonKey"] == ["2435240"]
    assert query["basisOfRecord"] == ["HUMAN_OBSERVATION"]
    assert query["geometry"][0].startswith("POLYGON((8.0 46.0")


###############################################################################
def test_gbif_provider_requires_bounded_non_antimeridian_extent() -> None:
    provider, _requested_urls = _provider_for_payload({})

    with pytest.raises(ProviderInvalidQueryError, match="bounded"):
        asyncio.run(
            provider.fetch(
                ProviderRequest(
                    capability_id="gbif_species_occurrences",
                    bbox=None,
                )
            )
        )

    with pytest.raises(ProviderInvalidQueryError, match="antimeridian"):
        asyncio.run(
            provider.fetch(
                ProviderRequest(
                    capability_id="gbif_species_occurrences",
                    bbox=(179.0, -10.0, -179.0, 10.0),
                )
            )
        )


###############################################################################
def test_gbif_provider_clamps_interactive_limit_to_300() -> None:
    provider, requested_urls = _provider_for_payload(
        {"count": 0, "endOfRecords": True, "results": []}
    )

    response = asyncio.run(
        provider.fetch(
            ProviderRequest(
                capability_id="gbif_species_occurrences",
                bbox=(8.0, 46.0, 9.0, 47.0),
                params={"limit": 999},
            )
        )
    )

    assert response.result_status == "valid_empty"
    assert response.payload["sampleLimit"] == 300
    assert parse_qs(urlparse(requested_urls[0]).query)["limit"] == ["300"]


###############################################################################
def test_gbif_provider_defaults_to_maximum_interactive_page() -> None:
    provider, requested_urls = _provider_for_payload(
        {"count": 0, "endOfRecords": True, "results": []}
    )

    response = asyncio.run(
        provider.fetch(
            ProviderRequest(
                capability_id="gbif_species_occurrences",
                bbox=(8.0, 46.0, 9.0, 47.0),
            )
        )
    )

    assert response.payload["sampleLimit"] == 300
    assert parse_qs(urlparse(requested_urls[0]).query)["limit"] == ["300"]


###############################################################################
def test_gbif_provider_marks_sampled_results() -> None:
    provider, _requested_urls = _provider_for_payload(
        {
            "count": 301,
            "endOfRecords": False,
            "results": [
                {
                    "key": 1,
                    "decimalLatitude": 46.2,
                    "decimalLongitude": 8.8,
                },
                {
                    "key": 2,
                    "decimalLatitude": 46.3,
                    "decimalLongitude": 8.9,
                },
            ],
        }
    )

    response = asyncio.run(
        provider.fetch(
            ProviderRequest(
                capability_id="gbif_species_occurrences",
                bbox=(8.0, 46.0, 9.0, 47.0),
                params={"limit": 2},
            )
        )
    )

    assert response.payload["sampled"] is True
    assert response.payload["totalMatched"] == 301
    assert response.payload["sampleLimit"] == 2
    assert any("limited to 2" in warning for warning in response.warnings)


###############################################################################
def test_gbif_provider_filters_invalid_coordinates_and_supports_empty_results() -> None:
    provider, _requested_urls = _provider_for_payload(
        {
            "count": 5,
            "endOfRecords": True,
            "results": [
                {"key": 1, "decimalLatitude": 46.0, "decimalLongitude": 8.0},
                {"key": 2, "decimalLatitude": 91.0, "decimalLongitude": 8.0},
                {"key": 3, "decimalLatitude": 46.0, "decimalLongitude": 181.0},
                {"key": 4, "decimalLatitude": "not-a-number", "decimalLongitude": 8.0},
                {"key": 5, "decimalLatitude": float("nan"), "decimalLongitude": 8.0},
            ],
        }
    )

    response = asyncio.run(
        provider.fetch(
            ProviderRequest(
                capability_id="gbif_species_occurrences",
                bbox=(8.0, 45.0, 9.0, 47.0),
            )
        )
    )

    assert response.result_status == "ok"
    assert [feature["id"] for feature in response.payload["features"]] == ["1"]

    empty_provider, _requested_urls = _provider_for_payload(
        {"count": 0, "endOfRecords": True, "results": []}
    )
    empty_response = asyncio.run(
        empty_provider.fetch(
            ProviderRequest(
                capability_id="gbif_species_occurrences",
                bbox=(8.0, 45.0, 9.0, 47.0),
            )
        )
    )
    assert empty_response.result_status == "valid_empty"
    assert empty_response.payload["features"] == []


###############################################################################
@pytest.mark.parametrize("payload", [[], {}, {"results": {}}])
def test_gbif_provider_rejects_malformed_payloads(payload: object) -> None:
    provider, _requested_urls = _provider_for_payload(payload)

    with pytest.raises(ProviderMalformedPayloadError):
        asyncio.run(
            provider.fetch(
                ProviderRequest(
                    capability_id="gbif_species_occurrences",
                    bbox=(8.0, 45.0, 9.0, 47.0),
                )
            )
        )


# --- test_openmeteo_elevation.py ---


###############################################################################
class StubOpenMeteoService(OpenMeteoService):
    # -------------------------------------------------------------------------
    def __init__(self) -> None:
        self.elevation_base_url = "https://api.open-meteo.com/v1/elevation"
        self.weather_base_url = "https://api.open-meteo.com/v1/forecast"
        self.air_quality_base_url = (
            "https://air-quality-api.open-meteo.com/v1/air-quality"
        )

    # -------------------------------------------------------------------------
    async def get_elevation(
        self, *, latitude: float, longitude: float
    ) -> dict[str, object]:
        return {
            "provider": "openmeteo",
            "kind": "terrain_elevation",
            "source_url": self.elevation_base_url,
            "fetched_at": "2026-09-03T12:00:00+00:00",
            "result_status": "ok",
            "result_type": "metadata",
            "partial": False,
            "latitude": latitude,
            "longitude": longitude,
            "elevation": 1234.0,
            "resolved_at": "2026-09-03T12:00:00+00:00",
            "observation_time": None,
            "units": {"elevation": "m"},
            "requested_variables": ["elevation"],
            "request_parameters": {
                "latitude": f"{latitude:.6f}",
                "longitude": f"{longitude:.6f}",
            },
            "spatial_resolution": "90 m Copernicus DEM GLO-90",
            "coverage": {
                "type": "point",
                "latitude": latitude,
                "longitude": longitude,
            },
            "attribution": "Data from Open-Meteo; Copernicus DEM GLO-90",
        }


###############################################################################
def test_openmeteo_provider_routes_and_normalizes_elevation() -> None:
    provider = OpenMeteoProvider(service=StubOpenMeteoService())
    request = ProviderRequest(
        capability_id="openmeteo_elevation",
        bbox=(8.5, 46.0, 8.5, 46.0),
    )

    response = asyncio.run(provider.fetch(request))

    assert response.result_status == "ok"
    assert response.result_type == "features"
    assert response.spatial_resolution == "90 m Copernicus DEM GLO-90"
    assert response.units == {"elevation": "m"}
    assert response.source_url == "https://api.open-meteo.com/v1/elevation"
    assert response.payload["kind"] == "terrain_elevation"
    features = response.payload["features"]
    assert isinstance(features, list)
    assert len(features) == 1
    feature = features[0]
    assert feature["category"] == "terrain"
    assert feature["elevation"] == 1234.0
    assert feature["latitude"] == 46.0
    assert feature["longitude"] == 8.5


###############################################################################
def _service_with_elevation_payload(
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, object],
) -> tuple[OpenMeteoService, list[dict[str, object]]]:
    service = OpenMeteoService(
        elevation_base_url="https://example.test/elevation",
        min_call_interval_s=0.05,
    )
    calls: list[dict[str, object]] = []

    async def fake_get_json(
        *, endpoint: str, params: dict[str, str]
    ) -> dict[str, object]:
        calls.append({"endpoint": endpoint, "params": params})
        return payload

    monkeypatch.setattr(service, "_get_json", fake_get_json)
    return service, calls


###############################################################################
def test_openmeteo_service_parses_numeric_elevation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, calls = _service_with_elevation_payload(
        monkeypatch, {"elevation": [1234.5]}
    )

    result = asyncio.run(service.get_elevation(latitude=46.0, longitude=8.5))

    assert result["result_status"] == "ok"
    assert result["elevation"] == 1234.5
    assert calls == [
        {
            "endpoint": "https://example.test/elevation",
            "params": {"latitude": "46.000000", "longitude": "8.500000"},
        }
    ]


###############################################################################
def test_openmeteo_service_marks_a_point_without_elevation_as_valid_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, _calls = _service_with_elevation_payload(
        monkeypatch, {"elevation": [None]}
    )

    result = asyncio.run(service.get_elevation(latitude=46.0, longitude=8.5))

    assert result["result_status"] == "valid_empty"
    assert result["elevation"] is None


###############################################################################
@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ({}, "must contain an elevation array"),
        ({"elevation": []}, "must contain an elevation array"),
        ({"elevation": "1234"}, "must contain an elevation array"),
        ({"elevation": ["1234"]}, "finite numeric value"),
    ],
)
def test_openmeteo_service_rejects_malformed_elevation_payload(
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, object],
    message: str,
) -> None:
    service, _calls = _service_with_elevation_payload(monkeypatch, payload)

    with pytest.raises(OpenMeteoRequestError, match=message):
        asyncio.run(service.get_elevation(latitude=46.0, longitude=8.5))


###############################################################################
def test_openmeteo_service_preserves_negative_elevation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service, _calls = _service_with_elevation_payload(
        monkeypatch, {"elevation": [-430.5]}
    )

    result = asyncio.run(service.get_elevation(latitude=31.5, longitude=35.5))

    assert result["result_status"] == "ok"
    assert result["elevation"] == -430.5


###############################################################################
def test_openmeteo_service_propagates_provider_request_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = OpenMeteoService(
        elevation_base_url="https://example.test/elevation",
        min_call_interval_s=0.05,
    )

    async def fail_get_json(**_kwargs: object) -> dict[str, object]:
        raise OpenMeteoRequestError("HTTP 503 from Open-Meteo")

    monkeypatch.setattr(service, "_get_json", fail_get_json)

    with pytest.raises(OpenMeteoRequestError, match="HTTP 503"):
        asyncio.run(service.get_elevation(latitude=46.0, longitude=8.5))


###############################################################################
def test_openmeteo_provider_translates_service_request_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = OpenMeteoService(
        elevation_base_url="https://example.test/elevation",
        min_call_interval_s=0.05,
    )

    async def fail_get_elevation(**_kwargs: float) -> dict[str, object]:
        raise OpenMeteoRequestError("HTTP 503 from Open-Meteo")

    monkeypatch.setattr(service, "get_elevation", fail_get_elevation)

    with pytest.raises(ProviderUnavailableError, match="HTTP 503"):
        asyncio.run(
            OpenMeteoProvider(service=service).fetch(
                ProviderRequest(
                    capability_id="openmeteo_elevation",
                    bbox=(8.5, 46.0, 8.5, 46.0),
                )
            )
        )


# --- test_overpass_residential_buildings.py ---


###############################################################################
class _BuildingService:
    default_radius_m = 1500.0

    # -------------------------------------------------------------------------
    async def get_residential_buildings(self, **kwargs):
        assert kwargs["latitude"] == 41.89
        assert kwargs["longitude"] == 12.49
        return {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "id": "way/1",
                    "geometry": {
                        "type": "Polygon",
                        "coordinates": [
                            [[12.49, 41.89], [12.50, 41.89], [12.49, 41.89]]
                        ],
                    },
                    "properties": {"building": "apartments"},
                }
            ],
        }


###############################################################################
def test_overpass_provider_routes_residential_capability_separately() -> None:
    async def _run() -> None:
        response = await OverpassProvider(service=_BuildingService()).fetch(  # type: ignore[arg-type]
            ProviderRequest(
                capability_id="overpass_residential_buildings",
                params={"latitude": 41.89, "longitude": 12.49},
            )
        )
        assert response.payload["type"] == "FeatureCollection"
        assert response.payload["features"][0]["properties"]["building"] == "apartments"
        assert "OpenStreetMap" in response.attribution[0]

    run_async_in_thread(_run())


###############################################################################
def test_residential_building_normalization_rejects_non_polygons() -> None:
    service = OverpassService()
    service._query_buildings = lambda **kwargs: {  # type: ignore[method-assign]
        "elements": [
            {"type": "node", "id": 1, "tags": {"building": "house"}},
            {
                "type": "way",
                "id": 2,
                "tags": {"building": "commercial"},
                "geometry": [
                    {"lat": 41.0, "lon": 12.0},
                    {"lat": 41.1, "lon": 12.1},
                    {"lat": 41.0, "lon": 12.0},
                ],
            },
        ]
    }
    payload = run_async_in_thread(
        service.get_residential_buildings(
            latitude=41.89,
            longitude=12.49,
            limit=10,
        )
    )
    assert payload["features"] == []


# --- group C provider fixes ---


###############################################################################
def _taxon_fetcher(requested: list[str]):  # noqa: ANN202
    async def fetcher(url: str, _headers: dict[str, str] | None = None) -> object:
        requested.append(url)
        if "species/match" in url:
            if "name=Aves" in url:
                return {"usageKey": 212, "matchType": "EXACT", "rank": "CLASS"}
            return {"matchType": "NONE"}
        if "species/search" in url:
            return {
                "results": [
                    {"key": 1, "scientificName": "Loose", "vernacularNames": []},
                    {
                        "key": 2475391,
                        "nubKey": 2475391,
                        "scientificName": "Merops",
                        "vernacularNames": [{"vernacularName": "Bee-Eater"}],
                    },
                ]
            }
        return {
            "count": 1,
            "results": [{"key": 7, "decimalLatitude": 46.2, "decimalLongitude": 8.8}],
        }

    return fetcher


###############################################################################
@pytest.mark.parametrize(
    ("params", "taxon_key", "applied"),
    [
        ({"filters": {"taxon": "Aves"}}, "212", ["taxon"]),
        ({"filters": {"species": "Aves"}}, "212", ["species"]),
        ({"taxon": "bee eater"}, "2475391", []),
        ({"taxonKey": 5231190}, "5231190", []),
    ],
)
def test_gbif_resolves_a_taxon_given_by_name(
    params: dict[str, object], taxon_key: str, applied: list[str]
) -> None:
    requested: list[str] = []
    response = asyncio.run(
        GBIFProvider(fetcher=_taxon_fetcher(requested)).fetch(
            ProviderRequest(
                capability_id="gbif_species_occurrences",
                bbox=(8.0, 46.0, 9.0, 47.0),
                params=params,
            )
        )
    )

    occurrence_url = requested[-1]
    assert parse_qs(urlparse(occurrence_url).query)["taxonKey"] == [taxon_key]
    assert response.applied_filters == applied


###############################################################################
def test_gbif_rejects_an_unmatched_taxon_instead_of_returning_unfiltered_records() -> (
    None
):
    requested: list[str] = []
    with pytest.raises(ProviderInvalidQueryError, match="could not match"):
        asyncio.run(
            GBIFProvider(fetcher=_taxon_fetcher(requested)).fetch(
                ProviderRequest(
                    capability_id="gbif_species_occurrences",
                    bbox=(8.0, 46.0, 9.0, 47.0),
                    params={"taxon": "birds"},
                )
            )
        )
    assert not any("occurrence/search" in url for url in requested)

    # A broken answer says nothing about whether the taxon exists.
    broken, _urls = _provider_for_payload({"error": "internal"})
    with pytest.raises(ProviderMalformedPayloadError):
        asyncio.run(
            broken.fetch(
                ProviderRequest(
                    capability_id="gbif_species_occurrences",
                    bbox=(8.0, 46.0, 9.0, 47.0),
                    params={"taxon": "birds"},
                )
            )
        )


###############################################################################
def test_gbif_flags_capped_results_as_truncated() -> None:
    provider, _urls = _provider_for_payload(
        {
            "count": 5,
            "results": [{"key": 1, "decimalLatitude": 46.2, "decimalLongitude": 8.8}],
        }
    )
    response = asyncio.run(
        provider.fetch(
            ProviderRequest(
                capability_id="gbif_species_occurrences",
                bbox=(8.0, 46.0, 9.0, 47.0),
                params={"limit": 1},
            )
        )
    )

    assert response.coverage is not None and response.coverage["truncated"] is True


###############################################################################
class _RecordingWeatherService:
    def __init__(self) -> None:
        self.window: tuple[datetime, datetime] | None = None

    # -------------------------------------------------------------------------
    async def get_weather_forecast(self, **kwargs: object) -> dict[str, object]:
        self.window = kwargs.get("window")  # type: ignore[assignment]
        assert self.window is not None
        start = self.window[0]
        hours = [
            {
                "time": (start + timedelta(hours=index)).strftime("%Y-%m-%dT%H:%M"),
                "temperature_2m": 1.0,
                "precipitation": 0.0,
            }
            for index in range(
                1, int((self.window[1] - start).total_seconds() // 3600) + 1
            )
        ]
        return {
            "kind": "weather_forecast",
            "latitude": 46.0,
            "longitude": 8.0,
            "elevation": 1668.0,
            "hourly_forecast": hours,
            "hourly_preview": hours[:6],
            "coverage": {"type": "point"},
        }


###############################################################################
def test_openmeteo_rejects_a_reversed_window() -> None:
    now = datetime.now(UTC)
    with pytest.raises(ProviderInvalidQueryError, match="before it starts"):
        asyncio.run(
            OpenMeteoProvider(service=_RecordingWeatherService()).fetch(  # type: ignore[arg-type]
                ProviderRequest(
                    capability_id="openmeteo_weather_forecast",
                    time=now + timedelta(days=3),
                    params={
                        "latitude": 46.0,
                        "longitude": 8.0,
                        "end_time_iso": (now + timedelta(days=1)).isoformat(),
                    },
                )
            )
        )


###############################################################################
@pytest.mark.parametrize(
    ("capability_id", "last_day"),
    [("openmeteo_weather_forecast", 15), ("openmeteo_air_quality_forecast", 6)],
)
def test_openmeteo_clips_a_window_to_the_last_servable_date_and_reports_partial(
    capability_id: str, last_day: int
) -> None:
    service = _RecordingWeatherService()
    service.get_air_quality_forecast = service.get_weather_forecast  # type: ignore[attr-defined]
    now = datetime.now(UTC)
    response = asyncio.run(
        OpenMeteoProvider(service=service).fetch(  # type: ignore[arg-type]
            ProviderRequest(
                capability_id=capability_id,
                time=now + timedelta(days=2),
                bbox=(7.9, 45.9, 8.1, 46.1),
                params={
                    "latitude": 46.0,
                    "longitude": 8.0,
                    "end_time_iso": (now + timedelta(days=40)).isoformat(),
                },
            )
        )
    )

    assert service.window is not None
    assert service.window[1].date() == (now + timedelta(days=last_day)).date()
    assert response.result_status == "partial"
    assert response.coverage is not None
    assert response.coverage["temporal_scope_satisfied"] is False
    assert response.payload["elevation"] == 1668.0
    assert any("part of the requested window" in item for item in response.warnings)


###############################################################################
def test_openmeteo_point_answer_to_a_wide_bbox_is_not_spatially_satisfied() -> None:
    response = asyncio.run(
        OpenMeteoProvider(service=StubOpenMeteoService()).fetch(  # type: ignore[arg-type]
            ProviderRequest(
                capability_id="openmeteo_elevation",
                bbox=(5.9, 45.8, 10.5, 47.8),
            )
        )
    )

    assert response.coverage is not None
    assert response.coverage["spatial_scope_satisfied"] is False
    assert any("single point" in item for item in response.warnings)


###############################################################################
class _FakeHttpResponse(io.BytesIO):
    def __enter__(self) -> "_FakeHttpResponse":
        return self

    # -------------------------------------------------------------------------
    def __exit__(self, *_args: object) -> None:
        self.close()


###############################################################################
def _pvgis_reply(tilt: float, aspect: float, optimal: bool) -> bytes:
    return json.dumps(
        {
            "inputs": {
                "mounting_system": {
                    "fixed": {
                        "slope": {"value": tilt, "optimal": optimal},
                        "azimuth": {"value": aspect, "optimal": optimal},
                    }
                }
            },
            "outputs": {"totals": {"fixed": {"E_y": 1500.0}}},
        }
    ).encode()


###############################################################################
def test_pvgis_states_assumed_angles_and_forwards_requested_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    urls: list[str] = []

    def fake_urlopen(request: object, timeout: float) -> _FakeHttpResponse:
        urls.append(request.full_url)  # type: ignore[attr-defined]
        query = parse_qs(urlparse(urls[-1]).query)
        optimal = "optimalangles" in query
        return _FakeHttpResponse(
            _pvgis_reply(36.0 if optimal else 20.0, 0.0 if optimal else 90.0, optimal)
        )

    monkeypatch.setattr(pvgis_module, "urlopen", fake_urlopen)
    default = asyncio.run(
        PVGISProvider().fetch(
            ProviderRequest(
                capability_id="pvgis_solar",
                params={"latitude": 41.9, "longitude": 12.5},
            )
        )
    )
    chosen = asyncio.run(
        PVGISProvider().fetch(
            ProviderRequest(
                capability_id="pvgis_solar",
                params={
                    "latitude": 41.9,
                    "longitude": 12.5,
                    "tilt_degrees": 20,
                    "azimuth_degrees": 270,
                },
            )
        )
    )

    assert parse_qs(urlparse(urls[0]).query)["optimalangles"] == ["1"]
    assert default.payload["assumptions"]["fixed_tilt_degrees"] == 36.0
    assert default.payload["assumptions"]["azimuth_degrees"] == 180.0
    query = parse_qs(urlparse(urls[1]).query)
    assert query["angle"] == ["20"] and query["aspect"] == ["90"]
    assert chosen.payload["assumptions"]["azimuth_degrees"] == 270.0


###############################################################################
def test_pvgis_client_error_is_an_invalid_query_with_the_upstream_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_urlopen(request: object, timeout: float) -> _FakeHttpResponse:
        raise HTTPError(
            "https://pvgis.test",
            400,
            "Bad Request",
            {},
            io.BytesIO(b'{"message": "Location over the sea"}'),  # type: ignore[arg-type]
        )

    monkeypatch.setattr(pvgis_module, "urlopen", fake_urlopen)
    with pytest.raises(ProviderInvalidQueryError, match="Location over the sea"):
        asyncio.run(
            PVGISProvider().fetch(
                ProviderRequest(
                    capability_id="pvgis_solar",
                    params={"latitude": 0.0, "longitude": -30.0},
                )
            )
        )


###############################################################################
def _soil_reply(raw: object) -> dict[str, object]:
    return {
        "properties": {
            "layers": [
                {
                    "name": "clay",
                    "unit_measure": {"d_factor": 10, "target_units": "%"},
                    "depths": [{"label": "5-15cm", "values": {"mean": raw}}],
                }
            ]
        }
    }


###############################################################################
@pytest.mark.parametrize(
    ("raw", "value", "status"), [(314, 31.4, "ok"), (None, None, "valid_empty")]
)
def test_soilgrids_returns_the_converted_point_value(
    raw: object, value: float | None, status: str
) -> None:
    async def fetcher(url: str, _headers: dict[str, str] | None = None) -> object:
        query = parse_qs(urlparse(url).query)
        assert query["depth"] == ["5-15cm"] and query["lat"] == ["42.000000"]
        return _soil_reply(raw)

    response = asyncio.run(
        SoilGridsProvider(fetcher=fetcher).fetch(
            ProviderRequest(
                capability_id="soilgrids_soil_properties",
                params={
                    "latitude": 42.0,
                    "longitude": 12.5,
                    "property": "clay",
                    "depth": "5-15cm",
                },
            )
        )
    )

    assert response.payload["value"] == value
    assert response.payload["unit"] == "%"
    assert response.result_status == status


###############################################################################
@pytest.mark.parametrize(
    "params",
    [
        {"property": "nope"},
        {"property": "clay", "depth": "0-1cm"},
        {"property": "ocs", "depth": "0-5cm"},
    ],
)
def test_soilgrids_rejects_an_invalid_property_or_depth(
    params: dict[str, object],
) -> None:
    with pytest.raises(ProviderInvalidQueryError):
        asyncio.run(
            SoilGridsProvider().fetch(
                ProviderRequest(
                    capability_id="soilgrids_soil_properties",
                    params={"latitude": 42.0, "longitude": 12.5, **params},
                )
            )
        )


###############################################################################
def test_eurostat_returns_the_latest_national_value() -> None:
    urls: list[str] = []

    async def fetcher(url: str, _headers: dict[str, str] | None = None) -> object:
        urls.append(url)
        return {
            "value": {"0": 121.0},
            "dimension": {
                "unit": {"category": {"label": {"I15_Q": "Quarterly index, 2015=100"}}},
                "geo": {"category": {"label": {"IT": "Italy"}}},
                "time": {"category": {"index": {"2026-Q2": 0}}},
            },
        }

    response = asyncio.run(
        EurostatProvider(fetcher=fetcher).fetch(
            ProviderRequest(
                capability_id="eurostat_housing_market",
                params={"latitude": 41.9, "longitude": 12.5},
            )
        )
    )

    query = parse_qs(urlparse(urls[0]).query)
    assert urlparse(urls[0]).path.endswith("/prc_hpi_q")
    assert query["geo"] == ["IT"] and query["lastTimePeriod"] == ["1"]
    assert response.payload["value"] == 121.0
    assert response.payload["period"] == "2026-Q2"
    assert response.payload["unit"] == "Quarterly index, 2015=100"
    assert response.payload["geoLevel"] == "country (NUTS 0)"
    assert "status" not in response.payload


###############################################################################
def test_nominatim_rejects_an_empty_query_and_orders_bbox_west_south_east_north() -> (
    None
):
    async def fetcher(url: str, _headers: dict[str, str] | None = None) -> object:
        return [
            {
                "place_id": 1,
                "lat": "41.9",
                "lon": "12.5",
                "display_name": "Rome",
                "boundingbox": ["41.8", "42.0", "12.4", "12.6"],
            }
        ]

    provider = NominatimProvider(fetcher=fetcher)
    with pytest.raises(ProviderInvalidQueryError):
        asyncio.run(
            provider.fetch(
                ProviderRequest(
                    capability_id="location_to_coordinates", params={"query": "  "}
                )
            )
        )
    response = asyncio.run(
        provider.fetch(
            ProviderRequest(
                capability_id="location_to_coordinates", params={"query": "Rome"}
            )
        )
    )

    assert response.payload["results"][0]["bbox"] == [12.4, 41.8, 12.6, 42.0]  # type: ignore[index]


###############################################################################
def test_wikidata_normalizes_partial_dates_and_falls_back_to_the_mul_label() -> None:
    statement = {
        "qualifiers": {
            "P585": [{"datavalue": {"value": {"time": "+2022-00-00T00:00:00Z"}}}]
        }
    }

    assert _point_in_time(statement) == "2022"
    assert _english({"mul": {"value": "Douglas Adams"}}) == "Douglas Adams"

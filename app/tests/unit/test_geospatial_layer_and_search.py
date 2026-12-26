from __future__ import annotations
from server.services.geospatial.cache import (
    CacheLookupStatus,
    GeospatialCache,
)
from server.services.geospatial.providers.base import ProviderRequest
from server.services.geospatial.catalog import GeospatialCatalogService
from server.services.geospatial.capability_registry import CapabilityRegistry
from server.services.geospatial.manifest_loader import GeospatialManifestLoader
from server.services.geospatial.runtime_registry import RuntimeRegistry
from tests.conftest import run_async_in_thread
from server.services.geospatial.providers.census import CensusProvider
import pytest
from server.services.geospatial.normalizers import (
    NormalizationError,
    deduplicate_poi_features,
    normalize_camera_feature,
    normalize_poi_category,
    normalize_poi_feature,
)

# --- test_geospatial_cache.py ---


###############################################################################
class _Clock:
    # -------------------------------------------------------------------------
    def __init__(self) -> None:
        self.value = 0.0

    # -------------------------------------------------------------------------
    def __call__(self) -> float:
        return self.value


###############################################################################
def test_geospatial_cache_returns_hit_stale_then_miss() -> None:
    clock = _Clock()
    cache = GeospatialCache(clock=clock)

    cache.set(
        "rainviewer:metadata",
        {"frame": 1},
        ttl_seconds=10,
        stale_while_revalidate_seconds=5,
    )

    assert cache.get("rainviewer:metadata").status == CacheLookupStatus.HIT
    clock.value = 11.0
    stale = cache.get("rainviewer:metadata")
    assert stale.status == CacheLookupStatus.STALE
    assert stale.value == {"frame": 1}
    clock.value = 16.0
    assert cache.get("rainviewer:metadata").status == CacheLookupStatus.MISS


###############################################################################
def test_geospatial_cache_sweeps_expired_entries_and_bounds_size() -> None:
    clock = _Clock()
    cache = GeospatialCache(clock=clock, max_entries=3)

    cache.set("old", 0, ttl_seconds=1, stale_while_revalidate_seconds=1)
    clock.value = 5.0
    cache.set("a", 1, ttl_seconds=60)
    cache.set("b", 2, ttl_seconds=60)
    assert list(cache._entries) == ["a", "b"]
    cache.set("c", 3, ttl_seconds=60)
    cache.set("d", 4, ttl_seconds=60)

    assert cache.get("a").status == CacheLookupStatus.MISS
    assert [cache.get(key).value for key in ("b", "c", "d")] == [2, 3, 4]


# --- test_geospatial_catalog_service.py ---


###############################################################################
class _CredentialRepo:
    # -------------------------------------------------------------------------
    def __init__(self, present: bool) -> None:
        self.present = present

    # -------------------------------------------------------------------------
    def get_active(self, *, provider: str, label: str):  # noqa: ANN201
        if self.present and provider == "tomtom" and label == "api_key":
            return object()
        return None


###############################################################################
def _service_with_credentials(present: bool) -> GeospatialCatalogService:
    manifest_loader = GeospatialManifestLoader()
    return GeospatialCatalogService(
        capability_registry=CapabilityRegistry(manifest_loader=manifest_loader),
        runtime_registry=RuntimeRegistry(
            manifest_loader=manifest_loader,
            credentials_repo=_CredentialRepo(present),  # type: ignore[arg-type]
        ),
    )


###############################################################################
def test_catalog_contains_grouped_capability_sections() -> None:
    catalog = _service_with_credentials(False).list_catalog()

    assert "providers" in catalog
    assert "basemaps" in catalog
    assert "overlays" in catalog
    assert "tools" in catalog
    assert any(item["id"] == "osm_default" for item in catalog["basemaps"])
    assert any(item["id"] == "openaq_air_quality" for item in catalog["overlays"])
    assert any(item["id"] == "get_weather_forecast" for item in catalog["tools"])


###############################################################################
def test_catalog_exposes_a_renderable_public_satellite_basemap() -> None:
    catalog = _service_with_credentials(False).list_catalog()
    satellite = next(
        item for item in catalog["basemaps"] if item["id"] == "esri_world_imagery"
    )

    render = satellite["render"]
    assert render["status"] == "available"
    assert "World_Imagery/MapServer/tile" in render["tile_url"]
    assert render["attribution"]


###############################################################################
def test_satellite_basemap_declares_location_execution_arguments() -> None:
    registry = CapabilityRegistry(manifest_loader=GeospatialManifestLoader())
    satellite = registry.get_capability("esri_world_imagery")

    assert satellite is not None
    argument_schema = satellite["metadata"]["argument_schema"]
    assert argument_schema["type"] == "object"
    assert "location" in argument_schema["properties"]
    assert "latitude" in argument_schema["properties"]
    assert "longitude" in argument_schema["properties"]


###############################################################################
def test_catalog_marks_key_required_capabilities_unavailable_without_credentials(
    monkeypatch,
) -> None:
    monkeypatch.delenv("TOMTOM_API_KEY", raising=False)

    catalog = _service_with_credentials(False).list_catalog()
    lookup = {item["id"]: item for item in catalog["capabilities"]}
    providers = {item["id"]: item for item in catalog["providers"]}

    assert lookup["tomtom_traffic_flow"]["requires_credentials"] is True
    assert lookup["tomtom_traffic_flow"]["is_available"] is False
    assert providers["tomtom"]["is_available"] is False


###############################################################################
def test_catalog_exposes_openchargemap_local_or_access_reason(monkeypatch) -> None:
    monkeypatch.delenv("AEGIS_OCM_SNAPSHOT_PATH", raising=False)

    catalog = _service_with_credentials(False).list_catalog()
    lookup = {item["id"]: item for item in catalog["capabilities"]}
    openchargemap = lookup["openchargemap_ev_charging"]

    assert openchargemap["requires_credentials"] is False
    assert openchargemap["is_available"] is False
    assert "Open Charge Map" in openchargemap["availability_reason"]
    assert "local snapshot" in openchargemap["availability_reason"]


###############################################################################
def test_catalog_marks_key_required_capabilities_available_with_saved_credentials(
    monkeypatch,
) -> None:
    monkeypatch.delenv("TOMTOM_API_KEY", raising=False)

    catalog = _service_with_credentials(True).list_catalog()
    lookup = {item["id"]: item for item in catalog["capabilities"]}
    providers = {item["id"]: item for item in catalog["providers"]}

    assert lookup["tomtom_traffic_flow"]["is_available"] is True
    assert providers["tomtom"]["is_available"] is True


###############################################################################
def test_catalog_exposes_snake_case_nested_api_metadata() -> None:
    catalog = _service_with_credentials(False).list_catalog()
    overlay = next(
        item for item in catalog["overlays"] if item["id"] == "openaq_air_quality"
    )

    assert set(overlay["reliability"]) == {
        "status",
        "last_audited",
        "known_limitations",
    }
    assert set(overlay["auth"]) == {
        "type",
        "required",
        "provider_key",
        "access_page_provider_id",
    }
    assert "lastAudited" not in overlay["reliability"]
    assert "providerKey" not in overlay["auth"]


# --- test_geospatial_choropleth_normalization.py ---


###############################################################################
def test_census_demographic_payload_uses_choropleth_contract() -> None:
    response = run_async_in_thread(
        CensusProvider().fetch(
            ProviderRequest(
                capability_id="census_acs_demographic_joins",
                bbox=(-78.0, 38.0, -77.0, 39.0),
            )
        )
    )

    assert response.payload["renderingMode"] == "choropleth"
    assert response.payload["classificationField"]
    assert response.attribution


# --- test_geospatial_layers.py ---


# --- test_geospatial_normalizers.py ---


###############################################################################
def test_normalize_poi_feature_accepts_common_coordinate_aliases() -> None:
    poi = normalize_poi_feature(
        {
            "id": "osm-1",
            "name": "Water point",
            "lat": "45.1",
            "lon": "7.2",
            "website": "https://example.test",
            "raw_tag": "drinking_water",
        },
        source="overpass",
        category="drinking_water",
    )

    assert poi.id == "osm-1"
    assert poi.latitude == 45.1
    assert poi.longitude == 7.2
    assert poi.metadata == {"raw_tag": "drinking_water"}


###############################################################################
def test_normalize_camera_feature_requires_official_url() -> None:
    with pytest.raises(NormalizationError):
        normalize_camera_feature(
            {"id": "cam-1", "latitude": 45.1, "longitude": 7.2},
            provider="windy_webcams",
            camera_type="webcam",
        )


###############################################################################
def test_normalize_camera_feature_defaults_to_no_embedding() -> None:
    camera = normalize_camera_feature(
        {
            "id": "cam-1",
            "name": "Pass camera",
            "latitude": 45.1,
            "longitude": 7.2,
            "official_url": "https://example.test/cam",
            "preview_image_url": "https://example.test/preview.jpg",
        },
        provider="windy_webcams",
        camera_type="webcam",
    )

    assert camera.embedding_allowed is False
    assert camera.embed_url is None
    assert camera.official_url == "https://example.test/cam"


###############################################################################
def test_normalize_poi_category_maps_optional_provider_sources() -> None:
    assert normalize_poi_category("charging station") == "ev_charging"
    assert normalize_poi_category("gas-station") == "fuel"
    assert normalize_poi_category("railway") == "rail"
    assert normalize_poi_category("pipeline") == "pipelines"
    assert normalize_poi_category("museum") == "tourism"
    assert normalize_poi_category("heliport") == "airports"
    assert normalize_poi_category("fuel stations") == "fuel"
    assert normalize_poi_category("power substation") == "power"
    assert normalize_poi_category("communication tower") == "telecom"
    assert normalize_poi_category("hiking trail") == "trails"
    assert normalize_poi_category("marina") == "ports"
    assert normalize_poi_category("railway station") == "rail"


###############################################################################
def test_deduplicate_poi_features_by_name_category_and_coordinates() -> None:
    first = normalize_poi_feature(
        {"id": "osm-1", "name": "Central Charger", "lat": 45.0, "lon": 7.0},
        source="overpass",
        category="charging_station",
    )
    duplicate = normalize_poi_feature(
        {"id": "ocm-1", "name": "Central Charger", "lat": 45.000004, "lon": 7.000004},
        source="openchargemap",
        category="ev_charging",
    )
    different = normalize_poi_feature(
        {"id": "other-1", "name": "Central Fuel", "lat": 45.0, "lon": 7.0},
        source="overpass",
        category="fuel",
    )

    deduplicated = deduplicate_poi_features([first, duplicate, different])

    assert [feature.id for feature in deduplicated] == ["osm-1", "other-1"]


# --- test_geospatial_service_regressions.py ---


###############################################################################
def test_local_camera_source_keeps_zero_coordinates_and_skips_unlocated_rows(
    tmp_path,
) -> None:
    import json

    from server.services.geospatial.providers.local_open_data import (
        LocalOpenDataProvider,
    )

    source = tmp_path / "dot_traffic_cameras.json"
    source.write_text(
        json.dumps(
            {
                "cameras": [
                    {
                        "id": "eq",
                        "latitude": 0,
                        "longitude": 12.5,
                        "source": "Agency A",
                    },
                    {"id": "ok", "lat": 41.9, "lon": 12.5, "source": "Agency A"},
                    {"id": "unknown", "latitude": 0, "longitude": 0},
                    {"id": "missing", "latitude": None, "longitude": 12.5},
                ]
            }
        ),
        encoding="utf-8",
    )
    provider = LocalOpenDataProvider(source_map={"dot_traffic_cameras": str(source)})

    response = run_async_in_thread(
        provider.fetch(ProviderRequest(capability_id="dot_traffic_cameras"))
    )

    coordinates = {
        feature["id"]: feature["geometry"]["coordinates"]
        for feature in response.payload["features"]
    }
    assert coordinates == {"eq": [12.5, 0.0], "ok": [12.5, 41.9]}
    assert response.attribution == ["Agency A"]
    assert response.warnings


###############################################################################
def test_local_open_data_without_a_source_is_unsupported() -> None:
    from server.services.geospatial.providers.base import ProviderUnsupportedError
    from server.services.geospatial.providers.local_open_data import (
        LocalOpenDataProvider,
    )

    with pytest.raises(ProviderUnsupportedError):
        run_async_in_thread(
            LocalOpenDataProvider(source_map={}).fetch(
                ProviderRequest(capability_id="tourism_webcams")
            )
        )


###############################################################################
def _overpass_service(monkeypatch, replies: dict[str, bytes]):
    import io
    from urllib.parse import unquote_plus

    from server.services.geospatial import overpass as overpass_module

    queries: list[str] = []

    class Reply(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def fake_urlopen(request, timeout):
        queries.append(unquote_plus(request.data.decode()))
        return Reply(replies[request.full_url])

    monkeypatch.setattr(overpass_module, "urlopen", fake_urlopen)
    service = overpass_module.OverpassService(
        base_url="https://main.test/api",
        fallback_urls=("https://mirror.test/api",),
        min_call_interval_s=0.05,
    )
    return service, queries


###############################################################################
@pytest.mark.parametrize(
    "bad_reply",
    [
        b"<html><body>Error: runtime error: open64 ...</body></html>",
        b'{"elements": [], "remark": "runtime error: Query timed out"}',
        b'{"error": "internal"}',
    ],
)
def test_overpass_broken_instance_answers_fail_over_to_the_mirror(
    monkeypatch, bad_reply
) -> None:
    good = (
        b'{"elements": [{"type": "way", "id": 7, "center": {"lat": 47.37, "lon": 8.54},'
        b' "tags": {"amenity": "hospital", "name": "Spital"}},'
        b' {"type": "node", "id": 7, "lat": 47.371, "lon": 8.541,'
        b' "tags": {"amenity": "hospital", "name": "Praxis"}}]}'
    )
    service, queries = _overpass_service(
        monkeypatch,
        {"https://main.test/api": bad_reply, "https://mirror.test/api": good},
    )

    result = run_async_in_thread(
        service.get_nearby_poi(
            latitude=47.37, longitude=8.54, radius_m=1000, amenity_tags=["hospital"]
        )
    )

    assert len(queries) == 2
    assert result["source_url"] == "https://mirror.test/api"
    # A node and a way may share a number, so the id carries the element type.
    assert {item["id"] for item in result["items"]} == {"way/7", "node/7"}


###############################################################################
@pytest.mark.parametrize(
    ("arguments", "returned", "truncated"),
    [
        # A named category is wanted in full, not cut to the browsing default.
        ({"categories": ["pharmacy"]}, 40, False),
        # More came back than was asked to be fetched: nearer ones may be missing.
        ({"categories": ["pharmacy"], "limit": 5}, 5, True),
        ({}, 30, True),
    ],
)
def test_overpass_never_drops_records_silently(
    monkeypatch, arguments, returned, truncated
) -> None:
    import json

    elements = [
        {
            "type": "node",
            "id": index,
            "lat": 47.0 + index / 100000,
            "lon": 8.0,
            "tags": {"amenity": "pharmacy", "name": f"P{index}"},
        }
        for index in range(1, 41)
    ]
    service, _ = _overpass_service(
        monkeypatch,
        {"https://main.test/api": json.dumps({"elements": elements}).encode()},
    )

    result = run_async_in_thread(
        service.get_nearby_poi(latitude=47.0, longitude=8.0, radius_m=1000, **arguments)
    )

    assert result["returned_results"] == returned
    assert result["truncated"] is truncated


###############################################################################
def test_overpass_buildings_include_relations_and_flag_the_limit(monkeypatch) -> None:
    def square(x: float, size: float) -> list[dict[str, float]]:
        return [
            {"lat": 47.0, "lon": x},
            {"lat": 47.0, "lon": x + size},
            {"lat": 47.0 + size, "lon": x + size},
            {"lat": 47.0 + size, "lon": x},
            {"lat": 47.0, "lon": x},
        ]

    import json

    elements = [
        {
            "type": "relation",
            "id": 1,
            "tags": {"building": "apartments"},
            "members": [
                {"type": "way", "role": "outer", "geometry": square(8.0, 0.01)},
                {"type": "way", "role": "inner", "geometry": square(8.002, 0.002)},
            ],
        },
        {
            "type": "way",
            "id": 2,
            "tags": {"building": "house"},
            "geometry": square(8.1, 0.001),
        },
    ]
    service, queries = _overpass_service(
        monkeypatch,
        {"https://main.test/api": json.dumps({"elements": elements}).encode()},
    )

    result = run_async_in_thread(
        service.get_residential_buildings(
            latitude=47.0, longitude=8.0, radius_m=500, limit=1
        )
    )

    assert "relation[" in queries[0]
    assert result["truncated"] is True
    relation = result["features"][0]
    assert relation["id"] == "relation/1"
    assert relation["geometry"]["type"] == "Polygon"
    assert len(relation["geometry"]["coordinates"]) == 2

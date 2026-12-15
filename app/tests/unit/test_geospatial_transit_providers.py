from __future__ import annotations
import pytest
import io
import zipfile
from tests.conftest import run_async_in_thread
from server.services.geospatial.providers.base import (
    ProviderRequest,
    ProviderUnavailableError,
)
from server.services.geospatial.providers.openchargemap import OpenChargeMapProvider
from server.services.geospatial.providers.overture import OvertureProvider
from datetime import UTC, datetime
from server.services.geospatial.providers.gtfs_realtime import GTFSRealtimeProvider
from server.services.geospatial.providers.gtfs_static import GTFSStaticProvider
from google.transit import gtfs_realtime_pb2

# --- test_geospatial_infrastructure_sources.py ---


###############################################################################
def test_openchargemap_infrastructure_source_normalizes_live_station() -> None:
    async def fetcher(url, headers):
        del url, headers
        return [
            {
                "ID": 1,
                "AddressInfo": {
                    "Title": "Fast Charge",
                    "Latitude": 41.9,
                    "Longitude": 12.5,
                    "AddressLine1": "1 Main St",
                },
            }
        ]

    response = run_async_in_thread(
        OpenChargeMapProvider(api_key="ocm-key", fetcher=fetcher).fetch(
            ProviderRequest(
                capability_id="openchargemap_ev_charging",
                params={"latitude": 41.9, "longitude": 12.5, "live": True},
            )
        )
    )

    assert response.payload["features"][0]["category"] == "ev_charging"
    assert response.payload["features"][0]["source"] == "openchargemap"


###############################################################################
def test_overture_maps_queries_ingested_places_index(tmp_path) -> None:
    index = tmp_path / "places.geojson"
    index.write_text(
        '{"type":"FeatureCollection","features":[{"type":"Feature","id":"p1","properties":{"name":"Clinic","category":"healthcare"},"geometry":{"type":"Point","coordinates":[12.5,41.9]}}]}',
        encoding="utf-8",
    )
    response = run_async_in_thread(
        OvertureProvider(places_path=index).fetch(
            ProviderRequest(capability_id="overture_maps_places", bbox=(12, 41, 13, 42))
        )
    )

    assert response.payload["features"][0]["source"] == "overture"
    assert response.payload["totalResults"] == 1


###############################################################################
def test_overture_maps_can_augment_local_places_with_overpass_and_deduplicate(
    tmp_path,
) -> None:
    index = tmp_path / "places.geojson"
    index.write_text(
        '{"type":"FeatureCollection","features":[{"type":"Feature","id":"overture-1","properties":{"name":"Cafe Roma","category":"cafe"},"geometry":{"type":"Point","coordinates":[12.5,41.9]}}]}',
        encoding="utf-8",
    )

    ###############################################################################
    class _FakeOverpass:
        default_radius_m = 500.0

        # -------------------------------------------------------------------------
        async def get_nearby_poi(self, **kwargs):  # noqa: ANN003
            assert kwargs["latitude"] == 41.9
            assert kwargs["longitude"] == 12.5
            return {
                "items": [
                    {
                        "id": "node-1",
                        "name": "Cafe Roma",
                        "amenity": "cafe",
                        "latitude": 41.9,
                        "longitude": 12.5,
                    }
                ]
            }

    response = run_async_in_thread(
        OvertureProvider(places_path=index, overpass_service=_FakeOverpass()).fetch(
            ProviderRequest(
                capability_id="overture_maps_places",
                bbox=(12, 41, 13, 42),
                params={
                    "augment_overpass": True,
                    "latitude": 41.9,
                    "longitude": 12.5,
                },
            )
        )
    )

    assert response.payload["augmentation"] == "overpass"
    assert response.payload["totalResults"] == 1
    assert "© OpenStreetMap contributors (ODbL)" in response.attribution


# --- test_gtfs_providers.py ---


###############################################################################
def _gtfs_zip() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "stops.txt",
            "stop_id,stop_name,stop_lat,stop_lon\ns1,Central,41.9,12.5\n",
        )
        archive.writestr(
            "routes.txt",
            "route_id,route_short_name,route_long_name,route_type\nr1,10,Central Loop,3\n",
        )
        archive.writestr(
            "agency.txt",
            "agency_id,agency_name,agency_url,agency_timezone\n"
            "a1,Metro Test,https://example.test,Europe/Rome\n",
        )
        archive.writestr(
            "calendar.txt",
            "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\n"
            "wk,1,1,1,1,1,0,0,20260101,20261231\n",
        )
        archive.writestr(
            "shapes.txt",
            "shape_id,shape_pt_lat,shape_pt_lon,shape_pt_sequence\n"
            "sh1,41.9,12.5,1\n"
            "sh1,42.0,12.6,2\n",
        )
    return buffer.getvalue()


###############################################################################
def test_gtfs_static_provider_normalizes_stops_routes_and_shapes() -> None:
    response = run_async_in_thread(
        GTFSStaticProvider().fetch(
            ProviderRequest(
                capability_id="gtfs_static",
                params={"feed_bytes": _gtfs_zip()},
            )
        )
    )

    assert response.payload["renderingMode"] == "clustered-points"
    assert response.payload["stops"][0]["name"] == "Central"
    assert response.payload["routes"][0]["shortName"] == "10"
    assert response.payload["agency"][0]["name"] == "Metro Test"
    assert response.payload["calendar"][0]["days"]["monday"] is True
    assert response.payload["shapes"][0]["geometry"]["type"] == "LineString"
    assert response.payload["summary"]["shapePointCount"] == 2


###############################################################################
def test_gtfs_static_provider_rejects_bad_zip() -> None:
    with pytest.raises(ProviderUnavailableError):
        run_async_in_thread(
            GTFSStaticProvider().fetch(
                ProviderRequest(
                    capability_id="gtfs_static",
                    params={"feed_bytes": b"not-a-zip"},
                )
            )
        )


###############################################################################
def test_gtfs_realtime_provider_normalizes_decoded_feed() -> None:
    now = int(datetime.now(UTC).timestamp())
    response = run_async_in_thread(
        GTFSRealtimeProvider().fetch(
            ProviderRequest(
                capability_id="gtfs_realtime",
                params={
                    "decoded_feed": {
                        "header": {"timestamp": now},
                        "entities": [
                            {
                                "vehicle": {
                                    "id": "v1",
                                    "tripId": "t1",
                                    "routeId": "r1",
                                    "position": {
                                        "latitude": 41.9,
                                        "longitude": 12.5,
                                    },
                                }
                            },
                            {"alert": {"effect": "DETOUR"}},
                            {"tripUpdate": {"tripId": "t2"}},
                        ],
                    }
                },
            )
        )
    )

    assert response.payload["renderingMode"] == "clustered-points"
    assert response.payload["vehicles"][0]["id"] == "v1"
    assert response.payload["summary"] == {
        "vehicleCount": 1,
        "renderedVehicleCount": 1,
        "alertCount": 1,
        "tripUpdateCount": 1,
    }
    assert response.payload["feedTimestamp"]
    assert response.payload["vehicleRenderingAllowed"] is True


###############################################################################
def test_gtfs_realtime_provider_suppresses_stale_vehicle_rendering() -> None:
    response = run_async_in_thread(
        GTFSRealtimeProvider().fetch(
            ProviderRequest(
                capability_id="gtfs_realtime",
                params={
                    "decoded_feed": {
                        "header": {"timestamp": 946684800},
                        "entities": [
                            {
                                "vehicle": {
                                    "id": "v1",
                                    "position": {
                                        "latitude": 41.9,
                                        "longitude": 12.5,
                                    },
                                }
                            }
                        ],
                    },
                    "feed_freshness_seconds": 120,
                },
            )
        )
    )

    assert response.payload["summary"]["vehicleCount"] == 1
    assert response.payload["summary"]["renderedVehicleCount"] == 0
    assert response.payload["vehicles"] == []
    assert response.payload["vehicleRenderingAllowed"] is False


# --- test_gtfs_realtime_alerts.py ---


###############################################################################
def test_gtfs_realtime_alerts_render_popup_fields() -> None:
    response = run_async_in_thread(
        GTFSRealtimeProvider().fetch(
            ProviderRequest(
                capability_id="gtfs_realtime",
                params={
                    "decoded_feed": {
                        "header": {"timestamp": 946684800},
                        "entities": [
                            {
                                "alert": {
                                    "cause": "CONSTRUCTION",
                                    "effect": "DETOUR",
                                    "header": "Route detour",
                                    "description": "Use alternate stop.",
                                    "activePeriods": [{"start": 1, "end": 2}],
                                }
                            }
                        ],
                    }
                },
            )
        )
    )

    alert = response.payload["alerts"][0]
    assert alert["cause"] == "CONSTRUCTION"
    assert alert["effect"] == "DETOUR"
    assert alert["header"] == "Route detour"
    assert alert["description"] == "Use alternate stop."
    assert alert["activePeriodCount"] == 1


# --- test_gtfs_realtime_provider.py ---


###############################################################################
def test_gtfs_realtime_provider_normalizes_trip_updates_alerts_and_vehicles() -> None:
    now = int(datetime.now(UTC).timestamp())

    response = run_async_in_thread(
        GTFSRealtimeProvider().fetch(
            ProviderRequest(
                capability_id="gtfs_realtime",
                params={
                    "decoded_feed": {
                        "header": {"timestamp": now},
                        "entities": [
                            {"tripUpdate": {"tripId": "trip-1", "routeId": "r1"}},
                            {"alert": {"effect": "DELAY", "header": "Delay"}},
                            {
                                "vehicle": {
                                    "id": "vehicle-1",
                                    "routeId": "r1",
                                    "position": {"latitude": 41.9, "longitude": 12.5},
                                }
                            },
                        ],
                    }
                },
            )
        )
    )

    assert response.payload["summary"]["tripUpdateCount"] == 1
    assert response.payload["summary"]["alertCount"] == 1
    assert response.payload["summary"]["vehicleCount"] == 1
    assert response.payload["vehicleRenderingAllowed"] is True


###############################################################################
def test_gtfs_realtime_provider_fetches_configured_protobuf_feed_url() -> None:
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    feed.header.timestamp = int(datetime.now(UTC).timestamp())
    entity = feed.entity.add()
    entity.id = "alert-1"
    entity.alert.effect = gtfs_realtime_pb2.Alert.DETOUR
    feed_bytes = feed.SerializeToString()
    calls: list[str] = []

    async def fetcher(url: str, headers: dict[str, str] | None = None) -> bytes:
        calls.append(url)
        return feed_bytes

    response = run_async_in_thread(
        GTFSRealtimeProvider(fetcher=fetcher).fetch(
            ProviderRequest(
                capability_id="gtfs_realtime",
                params={"feed_url": "https://agency.example/gtfs-rt.pb"},
            )
        )
    )

    assert calls == ["https://agency.example/gtfs-rt.pb"]
    assert response.payload["feedUrl"] == "https://agency.example/gtfs-rt.pb"
    assert response.payload["summary"]["alertCount"] == 1


# --- test_gtfs_static_ingestion.py ---


###############################################################################
def _sample_gtfs_static_zip() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(
            "stops.txt", "stop_id,stop_name,stop_lat,stop_lon\ns1,Central,41.9,12.5\n"
        )
        archive.writestr(
            "routes.txt",
            "route_id,route_short_name,route_long_name,route_type\nr1,10,Central Loop,3\n",
        )
        archive.writestr(
            "agency.txt",
            "agency_id,agency_name,agency_url,agency_timezone\na1,Metro Test,https://example.test,Europe/Rome\n",
        )
        archive.writestr(
            "calendar.txt",
            "service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\nwk,1,1,1,1,1,0,0,20260101,20261231\n",
        )
        archive.writestr(
            "shapes.txt",
            "shape_id,shape_pt_lat,shape_pt_lon,shape_pt_sequence\nsh1,41.9,12.5,1\nsh1,42.0,12.6,2\n",
        )
    return buffer.getvalue()


###############################################################################
def test_gtfs_static_provider_fetches_configured_feed_url() -> None:
    calls: list[str] = []

    async def fetcher(url: str, headers: dict[str, str] | None = None) -> bytes:
        calls.append(url)
        return _sample_gtfs_static_zip()

    response = run_async_in_thread(
        GTFSStaticProvider(fetcher=fetcher).fetch(
            ProviderRequest(
                capability_id="gtfs_static",
                params={"feed_url": "https://agency.example/gtfs.zip"},
            )
        )
    )

    assert calls == ["https://agency.example/gtfs.zip"]
    assert response.payload["feedUrl"] == "https://agency.example/gtfs.zip"
    assert response.payload["summary"]["stopCount"] == 1

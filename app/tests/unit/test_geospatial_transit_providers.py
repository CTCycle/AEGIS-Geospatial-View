from __future__ import annotations
import pytest
import io
import zipfile
from tests.conftest import run_async_in_thread
from server.services.geospatial.providers.base import (
    ProviderInvalidQueryError,
    ProviderMalformedPayloadError,
    ProviderRequest,
    ProviderUnsupportedError,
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
    assert str(tmp_path) not in str(response.payload)

    elsewhere = run_async_in_thread(
        OvertureProvider(places_path=index).fetch(
            ProviderRequest(capability_id="overture_maps_places", bbox=(0, 0, 1, 1))
        )
    )
    assert elsewhere.result_status == "valid_empty"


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
    stop, shape = response.payload["features"]
    assert stop["properties"]["name"] == "Central"
    assert stop["geometry"] == {"type": "Point", "coordinates": [12.5, 41.9]}
    assert response.result_type == "features"
    assert response.payload["routes"][0]["shortName"] == "10"
    assert response.payload["agency"][0]["name"] == "Metro Test"
    assert response.payload["calendar"][0]["days"]["monday"] is True
    assert shape["geometry"]["type"] == "LineString"
    assert response.payload["summary"]["shapePointCount"] == 2


###############################################################################
def test_gtfs_static_provider_rejects_bad_zip() -> None:
    with pytest.raises(ProviderMalformedPayloadError):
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
    assert response.payload["features"][0]["id"] == "v1"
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
    assert response.payload["features"] == []
    assert response.warnings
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

    # An empty body decodes as a feed with nothing in it.
    feed_bytes = b""
    with pytest.raises(ProviderMalformedPayloadError):
        run_async_in_thread(
            GTFSRealtimeProvider(fetcher=fetcher).fetch(
                ProviderRequest(
                    capability_id="gtfs_realtime",
                    params={"feed_url": "https://agency.example/gtfs-rt.pb"},
                )
            )
        )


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


###############################################################################
def test_gtfs_static_uses_the_configured_feed_and_requires_one(monkeypatch) -> None:
    calls: list[str] = []

    async def fetcher(url: str, headers: dict[str, str] | None = None) -> bytes:
        calls.append(url)
        return _sample_gtfs_static_zip()

    request = ProviderRequest(capability_id="gtfs_static", params={})
    monkeypatch.delenv("AEGIS_GTFS_STATIC_FEED_URL", raising=False)
    with pytest.raises(ProviderUnsupportedError):
        run_async_in_thread(GTFSStaticProvider(fetcher=fetcher).fetch(request))

    monkeypatch.setenv("AEGIS_GTFS_STATIC_FEED_URL", "https://agency.example/env.zip")
    response = run_async_in_thread(GTFSStaticProvider(fetcher=fetcher).fetch(request))

    assert calls == ["https://agency.example/env.zip"]
    assert response.attribution == ["Metro Test"]
    assert response.source_url == "https://agency.example/env.zip"


###############################################################################
def _realtime_feed(*, with_position: bool = True) -> bytes:
    feed = gtfs_realtime_pb2.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    feed.header.timestamp = int(datetime.now(UTC).timestamp())
    vehicle = feed.entity.add()
    vehicle.id = "e1"
    vehicle.vehicle.vehicle.id = "bus-1"
    vehicle.vehicle.trip.route_id = "r1"
    if with_position:
        vehicle.vehicle.position.latitude = 41.9
        vehicle.vehicle.position.longitude = 12.5
    alert = feed.entity.add()
    alert.id = "e2"
    alert.alert.effect = gtfs_realtime_pb2.Alert.DETOUR
    alert.alert.header_text.translation.add(text="Route detour", language="en")
    alert.alert.informed_entity.add(route_id="r1")
    trip = feed.entity.add()
    trip.id = "e3"
    trip.trip_update.trip.trip_id = "t1"
    trip.trip_update.trip.route_id = "r1"
    trip.trip_update.delay = 120
    trip.trip_update.stop_time_update.add(stop_id="s1").arrival.delay = 60
    return feed.SerializeToString()


###############################################################################
def test_gtfs_realtime_keeps_alert_text_route_and_delay(monkeypatch) -> None:
    async def fetcher(url: str, headers: dict[str, str] | None = None) -> bytes:
        return _realtime_feed()

    monkeypatch.setenv("AEGIS_GTFS_REALTIME_FEED_URL", "https://agency.example/rt.pb")
    response = run_async_in_thread(
        GTFSRealtimeProvider(fetcher=fetcher).fetch(
            ProviderRequest(capability_id="gtfs_realtime", params={})
        )
    )

    payload = response.payload
    vehicle = payload["features"][0]
    assert vehicle["geometry"]["coordinates"] == [12.5, 41.9]
    assert vehicle["properties"]["routeId"] == "r1"
    assert response.result_type == "features"
    assert payload["alerts"][0]["header"] == "Route detour"
    assert payload["alerts"][0]["effect"] == "DETOUR"
    assert payload["alerts"][0]["informedEntities"] == [{"routeId": "r1"}]
    assert payload["tripUpdates"][0]["routeId"] == "r1"
    assert payload["tripUpdates"][0]["delay"] == 120
    assert payload["tripUpdates"][0]["stopTimeUpdates"][0]["arrivalDelay"] == 60


###############################################################################
def test_gtfs_realtime_skips_vehicles_without_a_position() -> None:
    response = run_async_in_thread(
        GTFSRealtimeProvider().fetch(
            ProviderRequest(
                capability_id="gtfs_realtime",
                params={"feed_bytes": _realtime_feed(with_position=False)},
            )
        )
    )

    assert response.payload["features"] == []
    assert response.payload["summary"]["vehicleCount"] == 1


###############################################################################
def test_gtfs_realtime_rejects_a_feed_that_is_not_protobuf() -> None:
    with pytest.raises(ProviderMalformedPayloadError):
        run_async_in_thread(
            GTFSRealtimeProvider().fetch(
                ProviderRequest(
                    capability_id="gtfs_realtime",
                    params={"feed_bytes": b"<html>not a feed</html>"},
                )
            )
        )


###############################################################################
def _mobility_provider(tmp_path, rows: list[str]):
    from server.services.geospatial.providers.mobility_database import (
        MobilityDatabaseProvider,
    )

    header = (
        "id,data_type,provider,urls.direct_download,urls.latest,"
        "location.bounding_box.minimum_latitude,location.bounding_box.maximum_latitude,"
        "location.bounding_box.minimum_longitude,location.bounding_box.maximum_longitude"
    )
    catalog = tmp_path / "feeds.csv"
    catalog.write_text("\n".join([header, *rows]), encoding="utf-8")
    return MobilityDatabaseProvider(catalog_path=catalog)


###############################################################################
def test_mobility_database_separates_realtime_urls_and_flags_truncation(
    tmp_path,
) -> None:
    box = "41.7,42.1,12.2,12.8"
    rows = [
        f"mdb-1,gtfs,Roma,https://x.test/static.zip,https://m.test/latest.zip,{box}",
        f"mdb-2,gtfs_rt,Roma,https://x.test/rt.pb,,{box}",
        f"mdb-3,gtfs,Roma Nord,https://x.test/n.zip,,{box}",
        f"mdb-4,gbfs,Roma,https://x.test/bikes,,{box}",
    ]
    response = run_async_in_thread(
        _mobility_provider(tmp_path, rows).fetch(
            ProviderRequest(
                capability_id="mobility_database_feeds",
                bbox=(12.2, 41.7, 12.8, 42.1),
                params={"limit": 2, "query": "GTFS Roma"},
            )
        )
    )

    feeds = {feed["id"]: feed for feed in response.payload["feeds"]}
    assert feeds["mdb-2"]["realtimeUrl"] == "https://x.test/rt.pb"
    assert feeds["mdb-2"]["staticFeedUrl"] is None
    assert feeds["mdb-1"]["staticFeedUrl"] == "https://m.test/latest.zip"
    assert response.coverage and response.coverage["truncated"] is True
    assert response.payload["matchCount"] == 3
    assert response.warnings


###############################################################################
@pytest.mark.parametrize(
    "params",
    [
        {"country": "Denmark"},
        {"country": "DK"},
        {"filters": {"country": "DNK"}},
        {"location": "Denmark"},
        {"query": "denmark gtfs"},
        {"location": "Aarhus"},
    ],
)
def test_mobility_database_narrows_to_the_named_country(tmp_path, params) -> None:
    from server.services.geospatial.providers.mobility_database import (
        MobilityDatabaseProvider,
    )

    catalog = tmp_path / "feeds.csv"
    catalog.write_text(
        "id,data_type,provider,location.country_code,location.municipality\n"
        "mdb-1,gtfs,Midttrafik,DK,Aarhus\n"
        "mdb-2,gtfs,Carris,PT,Lisboa\n",
        encoding="utf-8",
    )
    response = run_async_in_thread(
        MobilityDatabaseProvider(catalog_path=catalog).fetch(
            ProviderRequest(capability_id="mobility_database_feeds", params=params)
        )
    )

    assert [feed["id"] for feed in response.payload["feeds"]] == ["mdb-1"]
    assert response.payload["feeds"][0]["country"] == "Denmark"


###############################################################################
def test_mobility_database_rejects_an_unknown_country(tmp_path) -> None:
    with pytest.raises(ProviderInvalidQueryError):
        run_async_in_thread(
            _mobility_provider(tmp_path, []).fetch(
                ProviderRequest(
                    capability_id="mobility_database_feeds",
                    params={"country": "Atlantis"},
                )
            )
        )


###############################################################################
def test_mobility_database_rejects_an_inverted_bbox(tmp_path) -> None:
    with pytest.raises(ProviderInvalidQueryError):
        run_async_in_thread(
            _mobility_provider(tmp_path, []).fetch(
                ProviderRequest(
                    capability_id="mobility_database_feeds",
                    bbox=(12.8, 42.1, 12.2, 41.7),
                )
            )
        )


###############################################################################
def _redirecting_client(monkeypatch, routes: dict[str, str | bytes]):
    import httpx

    from server.services.geospatial.providers import http as provider_http

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        target = routes[str(request.url)]
        if isinstance(target, str):
            return httpx.Response(307, headers={"location": target})
        return httpx.Response(200, content=target)

    monkeypatch.setattr(
        provider_http,
        "_ASYNC_HTTP_CLIENT",
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    return provider_http, seen


###############################################################################
def test_fetch_bytes_follows_public_https_redirects(monkeypatch) -> None:
    provider_http, seen = _redirecting_client(
        monkeypatch,
        {"https://a.test/feed": "/final.zip", "https://a.test/final.zip": b"data"},
    )

    body = run_async_in_thread(provider_http.fetch_bytes_url("https://a.test/feed"))

    assert body == b"data"
    assert seen == ["https://a.test/feed", "https://a.test/final.zip"]


###############################################################################
@pytest.mark.parametrize(
    "target",
    [
        "http://a.test/plain",
        "https://127.0.0.1/admin",
        "https://localhost/admin",
        "https://user:pw@a.test/x",
        "https://169.254.169.254/latest",
    ],
)
def test_fetch_bytes_refuses_unsafe_redirect_targets(monkeypatch, target) -> None:
    from server.services.geospatial.providers.base import ProviderUnavailableError

    provider_http, seen = _redirecting_client(
        monkeypatch, {"https://a.test/feed": target}
    )

    with pytest.raises(ProviderUnavailableError):
        run_async_in_thread(provider_http.fetch_bytes_url("https://a.test/feed"))

    assert seen == ["https://a.test/feed"]


###############################################################################
def test_fetch_bytes_stops_after_a_bounded_number_of_redirects(monkeypatch) -> None:
    from server.services.geospatial.providers.base import ProviderUnavailableError

    provider_http, seen = _redirecting_client(
        monkeypatch, {"https://a.test/loop": "https://a.test/loop"}
    )

    with pytest.raises(ProviderUnavailableError):
        run_async_in_thread(provider_http.fetch_bytes_url("https://a.test/loop"))

    assert len(seen) == provider_http.MAX_REDIRECTS + 1

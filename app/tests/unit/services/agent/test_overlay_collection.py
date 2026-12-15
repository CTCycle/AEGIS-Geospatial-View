from __future__ import annotations

from server.contracts.geospatial import (
    MapSession,
    OverlayCollectionState,
    OverlayInstance,
    ViewportPolicy,
)
from server.domain.agent.decision import ResolvedLocation
from server.services.agent.overlay_collection import OverlayCollectionService


###############################################################################
def _instance(
    instance_id: str,
    capability_id: str,
    *,
    label: str,
    scope_key: str,
    latitude: float,
    longitude: float,
    visible: bool = True,
) -> OverlayInstance:
    return OverlayInstance(
        instance_id=instance_id,
        capability_id=capability_id,
        label=label,
        provider="openmeteo",
        overlay_type="raster",
        rendering_mode="raster-tile",
        scope_key=scope_key,
        scope={"kind": "location", "label": scope_key},
        resolved_location={
            "label": scope_key,
            "latitude": latitude,
            "longitude": longitude,
            "country": "Switzerland",
        },
        visible=visible,
        descriptor={"id": instance_id, "label": label, "capability_id": capability_id},
    )


###############################################################################
def test_provider_candidate_is_committed_against_active_revision_without_dropping_state() -> (
    None
):
    location = ResolvedLocation(
        label="Zurich", latitude=47.37, longitude=8.54, country="Switzerland"
    )
    viewport = ViewportPolicy(center_latitude=47.37, center_longitude=8.54)
    active = MapSession(
        session_id="active",
        resolved_location=location,
        basemap_id="osm_default",
        viewport=viewport,
        overlay_collection=OverlayCollectionState(revision=1),
    )
    fetched = active.model_copy(
        update={
            "session_id": "fetched",
            "overlay_collection": OverlayCollectionState(
                instances=[
                    OverlayInstance(
                        instance_id="catalog-weather",
                        capability_id="openmeteo_weather_forecast",
                        label="Weather",
                        provider="openmeteo",
                        overlay_type="raster",
                        rendering_mode="metadata-only",
                        descriptor={
                            "id": "catalog-weather",
                            "capability_id": "openmeteo_weather_forecast",
                            "label": "Weather",
                            "provider": "openmeteo",
                            "type": "raster",
                            "rendering_mode": "metadata-only",
                        },
                    )
                ]
            ),
        }
    )
    merged_collection = OverlayCollectionService.merge_instances(
        active.overlay_collection,
        fetched.overlay_collection.instances,
    )
    updated = OverlayCollectionService.merge_into_map_session(
        active,
        merged_collection,
    )

    assert updated.overlay_collection.revision == 2
    assert len(updated.overlay_collection.instances) == 1
    assert updated.overlay_collection.instances[0].capability_id == (
        "openmeteo_weather_forecast"
    )


###############################################################################
def test_merge_replaces_only_the_authoritative_collection() -> None:
    weather = _instance(
        "weather-zurich",
        "openmeteo_weather_forecast",
        label="Weather",
        scope_key="Zurich",
        latitude=47.37,
        longitude=8.54,
    )
    session = MapSession(
        session_id="fetched",
        resolved_location=ResolvedLocation(
            label="Zurich", latitude=47.37, longitude=8.54
        ),
        basemap_id="osm_default",
        viewport=ViewportPolicy(center_latitude=47.37, center_longitude=8.54),
        overlay_collection=OverlayCollectionState(),
    )

    merged = OverlayCollectionService.merge_into_map_session(
        session,
        OverlayCollectionState(instances=[weather]),
    )

    assert merged.overlay_collection.instances == [weather]
    serialized = merged.model_dump(mode="json")
    assert "overlay_ids" not in serialized
    assert "overlays" not in serialized
    assert "failed_overlays" not in serialized


###############################################################################
def test_tool_overlay_instances_merge_into_active_map_without_refetch() -> None:
    location = ResolvedLocation(
        label="Rome",
        latitude=41.9028,
        longitude=12.4964,
        country="Italy",
    )
    active_overlay = _instance(
        "weather-rome",
        "openmeteo_weather_forecast",
        label="Weather",
        scope_key="Rome",
        latitude=location.latitude,
        longitude=location.longitude,
    )
    active = MapSession(
        session_id="active",
        resolved_location=location,
        basemap_id="esri_world_imagery",
        basemap={"id": "esri_world_imagery", "label": "Satellite Imagery"},
        viewport=ViewportPolicy(
            center_latitude=location.latitude,
            center_longitude=location.longitude,
        ),
        overlay_collection=OverlayCollectionState(instances=[active_overlay]),
    )
    fetched_overlay = _instance(
        "hydrography-rome",
        "census_tigerweb_hydrography",
        label="Hydrography",
        scope_key="Rome",
        latitude=location.latitude,
        longitude=location.longitude,
    )
    fetched = active.model_copy(
        update={
            "session_id": "fetched",
            "basemap_id": "osm_default",
            "basemap": {"id": "osm_default", "label": "OpenStreetMap"},
            "payload": {"source": "provider-tool"},
            "overlay_collection": OverlayCollectionState(instances=[fetched_overlay]),
        }
    )
    merged_collection = OverlayCollectionService.merge_instances(
        active.overlay_collection,
        fetched.overlay_collection.instances,
    )
    merged = OverlayCollectionService.merge_into_map_session(
        active,
        merged_collection,
    )

    assert isinstance(merged, MapSession)
    assert merged.payload == {}
    assert merged.resolved_location == location
    assert merged.basemap_id == "esri_world_imagery"
    assert merged.basemap == {"id": "esri_world_imagery", "label": "Satellite Imagery"}
    assert {
        instance.capability_id for instance in merged.overlay_collection.instances
    } == {
        "openmeteo_weather_forecast",
        "census_tigerweb_hydrography",
    }
    assert merged.overlay_collection.revision == 1


###############################################################################
def test_server_side_prepared_sessions_are_merged_without_reembedding_payload() -> None:
    location = ResolvedLocation(
        label="Rome",
        latitude=41.9028,
        longitude=12.4964,
        country="Italy",
    )
    overlay = _instance(
        "raster-rome",
        "rainviewer_precipitation_radar",
        label="Precipitation radar",
        scope_key="Rome",
        latitude=location.latitude,
        longitude=location.longitude,
    )
    prepared = MapSession(
        session_id="prepared-raster",
        resolved_location=location,
        basemap_id="osm_default",
        viewport=ViewportPolicy(
            center_latitude=location.latitude,
            center_longitude=location.longitude,
        ),
        overlay_collection=OverlayCollectionState(instances=[overlay]),
    )
    prepared_second = prepared.model_copy(
        update={
            "overlay_collection": OverlayCollectionState(
                instances=[
                    overlay.model_copy(
                        update={
                            "instance_id": "vector-rome",
                            "capability_id": "openmeteo_weather_forecast",
                            "label": "Weather observations",
                            "overlay_type": "point",
                            "rendering_mode": "circle",
                        }
                    )
                ]
            )
        }
    )
    merged_collection = OverlayCollectionService.merge_instances(
        prepared.overlay_collection,
        prepared_second.overlay_collection.instances,
    )
    merged = OverlayCollectionService.merge_into_map_session(
        prepared,
        merged_collection,
    )

    assert isinstance(merged, MapSession)
    assert {item.capability_id for item in merged.overlay_collection.instances} == {
        "rainviewer_precipitation_radar",
        "openmeteo_weather_forecast",
    }


###############################################################################
def test_multi_target_overlay_merge_preserves_each_location_scope() -> None:
    paris = ResolvedLocation(
        label="Paris, France",
        latitude=48.8566,
        longitude=2.3522,
        country="France",
    )
    london = ResolvedLocation(
        label="London, United Kingdom",
        latitude=51.5074,
        longitude=-0.1278,
        country="United Kingdom",
    )
    paris_overlay = _instance(
        "earthquake-paris",
        "usgs_earthquakes",
        label="Earthquakes",
        scope_key="Paris",
        latitude=paris.latitude,
        longitude=paris.longitude,
    ).model_copy(update={"resolved_location": paris})
    london_overlay = _instance(
        "earthquake-london",
        "usgs_earthquakes",
        label="Earthquakes",
        scope_key="London",
        latitude=london.latitude,
        longitude=london.longitude,
    ).model_copy(update={"resolved_location": london})
    paris_session = MapSession(
        session_id="paris-session",
        resolved_location=paris,
        basemap_id="osm_default",
        viewport=ViewportPolicy(
            center_latitude=paris.latitude,
            center_longitude=paris.longitude,
            radius_m=20_000,
        ),
        bounds=[2.0, 48.5, 2.7, 49.1],
        overlay_collection=OverlayCollectionState(instances=[paris_overlay]),
    )
    london_session = paris_session.model_copy(
        update={
            "session_id": "london-session",
            "resolved_location": london,
            "viewport": ViewportPolicy(
                center_latitude=london.latitude,
                center_longitude=london.longitude,
                radius_m=20_000,
            ),
            "bounds": [-0.5, 51.2, 0.3, 51.8],
            "overlay_collection": OverlayCollectionState(instances=[london_overlay]),
        }
    )
    merged_collection = OverlayCollectionService.merge_instances(
        paris_session.overlay_collection,
        london_session.overlay_collection.instances,
    )
    merged = OverlayCollectionService.merge_into_map_session(
        paris_session,
        merged_collection,
    )

    assert isinstance(merged, MapSession)
    scoped = {
        instance.scope_key: instance.resolved_location.label
        for instance in merged.overlay_collection.instances
    }
    assert scoped == {"Paris": "Paris, France", "London": "London, United Kingdom"}


###############################################################################
def test_overlay_merge_does_not_drop_unrelated_existing_layers() -> None:
    location = ResolvedLocation(label="Rome", latitude=41.9, longitude=12.5)
    old = _instance(
        "old",
        "old_search",
        label="Old search",
        scope_key="Rome",
        latitude=41.9,
        longitude=12.5,
    )
    new = _instance(
        "new",
        "new_search",
        label="New search",
        scope_key="Rome",
        latitude=41.9,
        longitude=12.5,
    )
    active = MapSession(
        session_id="active",
        resolved_location=location,
        basemap_id="osm_default",
        viewport=ViewportPolicy(center_latitude=41.9, center_longitude=12.5),
        overlay_collection=OverlayCollectionState(instances=[old]),
    )
    merged_collection = OverlayCollectionService.merge_instances(
        active.overlay_collection,
        [new],
    )
    merged = OverlayCollectionService.merge_into_map_session(
        active,
        merged_collection,
    )

    assert isinstance(merged, MapSession)
    assert [
        instance.capability_id for instance in merged.overlay_collection.instances
    ] == [
        "old_search",
        "new_search",
    ]


###############################################################################
def test_overlay_instance_ignores_inspections_from_stored_sessions() -> None:
    stored = _instance(
        "a", "cap", label="A", scope_key="a", latitude=1.0, longitude=2.0
    ).model_dump(mode="json")
    stored["inspections"] = [{"inspection_id": "old", "title": "Old", "fields": []}]

    restored = OverlayInstance.model_validate(stored)

    assert "inspections" not in restored.model_dump()

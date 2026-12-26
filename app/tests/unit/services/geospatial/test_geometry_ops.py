from __future__ import annotations

import math

import pytest

from server.services.geospatial import geometry_ops
from server.contracts.geospatial import ViewportPolicy
from server.services.agent_runs.render_completion import _visible_fraction
from server.services.geospatial.geometry_ops import (
    GeometryOperationError,
    extent_bbox,
)
from server.services.geospatial.map_session_builder import (
    _valid_bbox,
    _viewport_for_bbox,
)
from server.services.agent.tool_handlers.evidence import _apply_operations, _properties


def square(
    name: str, west: float, south: float, size: float, ref: str = "regions"
) -> dict[str, object]:
    ring = [
        [west, south],
        [west + size, south],
        [west + size, south + size],
        [west, south + size],
        [west, south],
    ]
    return {
        "type": "Feature",
        "geometry": {"type": "Polygon", "coordinates": [ring]},
        "properties": {"name": name, "source_ref": ref},
    }


def point(
    lon: float, lat: float, ref: str = "quakes", **values: object
) -> dict[str, object]:
    return {"longitude": lon, "latitude": lat, "source_ref": ref, **values}


###############################################################################
def test_geodesic_area_and_true_distance_buffer() -> None:
    # One degree square at the equator is about 12,309 km².
    [record], error = _apply_operations([square("eq", 0, 0, 1)], [{"op": "area"}])
    assert error is None and _properties(record)["area_km2"] == pytest.approx(
        12_309, rel=0.01
    )

    [buffered], error = _apply_operations(
        [point(10, 60)], [{"op": "buffer", "distance_km": 10}]
    )
    assert error is None and buffered["buffer_km"] == 10
    # A 10 km radius is πr² regardless of latitude.
    assert buffered["area_km2"] == pytest.approx(math.pi * 100, rel=0.01)


###############################################################################
def test_spatial_join_counts_attaches_and_filters_by_distance() -> None:
    records = [
        square("north", 0, 1, 1),
        square("south", 0, 0, 1),
        point(0.5, 1.5, magnitude=4.1),
        point(0.4, 1.6, magnitude=3.0),
        point(5, 5, magnitude=2.0),
    ]
    join = {"op": "spatial_join", "target_ref": "regions", "join_ref": "quakes"}
    counted, error = _apply_operations([dict(item) for item in records], [join])
    assert error is None
    assert {
        _properties(item)["name"]: _properties(item)["joined_count"] for item in counted
    } == {"north": 2, "south": 0}

    attached, _ = _apply_operations(records, [{**join, "mode": "attach"}])
    north = next(item for item in attached if _properties(item)["name"] == "north")
    assert _properties(north)["join_magnitude"] == 4.1

    near = [
        point(0, 0, ref="schools", name="near"),
        point(1, 1, ref="schools", name="far"),
        square("flood", 0.01, -0.5, 0.5, ref="flood"),
    ]
    # Live 2026-12-26: a join gave only a count, and the answer guessed which
    # hospital each pharmacy was near.
    kept, error = _apply_operations(
        near,
        [
            {
                "op": "spatial_join",
                "target_ref": "schools",
                "join_ref": "flood",
                "predicate": "within_distance",
                "distance_km": 2,
                "mode": "filter",
            }
        ],
    )
    assert error is None and [item["name"] for item in kept] == ["near"]
    assert kept[0]["joined_names"] == "flood"


###############################################################################
def test_overlay_refuses_point_footprints_and_clips_points() -> None:
    zones = [square("zone", 0, 0, 1, ref="zones")]
    events = [point(0.5, 0.5, ref="events"), point(3, 3, ref="events")]
    _, error = _apply_operations(
        events + zones, [{"op": "overlay", "left_ref": "zones", "right_ref": "events"}]
    )
    assert error is not None and "polygon footprints" in error

    clipped, error = _apply_operations(
        events + zones,
        [{"op": "overlay", "left_ref": "events", "right_ref": "zones", "kind": "clip"}],
    )
    assert error is None and len(clipped) == 1

    halves = [square("a", 0, 0, 1, ref="left"), square("b", 0.5, 0, 1, ref="right")]
    [piece], error = _apply_operations(
        halves, [{"op": "overlay", "left_ref": "left", "right_ref": "right"}]
    )
    assert error is None and _properties(piece)["area_km2"] == pytest.approx(
        12_309 / 2, rel=0.01
    )


###############################################################################
def test_geometry_operations_are_bounded() -> None:
    too_many = [point(0, 0) for _ in range(geometry_ops.MAX_GEOMETRY_RECORDS + 1)]
    _, error = _apply_operations(too_many, [{"op": "buffer", "distance_km": 1}])
    assert error is not None and "at most" in error
    with pytest.raises(GeometryOperationError):
        geometry_ops.buffer_km(geometry_ops.record_geometry(point(0, 0)), 501)  # type: ignore[arg-type]


###############################################################################
def test_buffering_a_parent_area_of_the_place_is_refused() -> None:
    # Live 2026-12-12 (qwen3.5:2b): "5 km around the centre of Lausanne" buffered
    # the Vaud canton polygon (5,492 km2) and was reported as done.
    from server.domain.agent.capability_route import AgentPhase, AgentRunState
    from server.domain.agent.decision import ResolvedLocation
    from server.services.agent.tool_handlers.evidence import (
        _enclosing_area_buffer_error,  # pyright: ignore[reportPrivateUsage]
    )

    def square(name: str, west: float, south: float, east: float, north: float):
        ring = [
            [west, south],
            [east, south],
            [east, north],
            [west, north],
            [west, south],
        ]
        return {
            "type": "Feature",
            "geometry": {"type": "Polygon", "coordinates": [ring]},
            "properties": {"name": name, "source_ref": "boundaries"},
        }

    state = AgentRunState(
        request_id="r",
        conversation_id="c",
        phase=AgentPhase.RECEIVE_REQUEST,
        user_message="Draw a 5 km buffer polygon around the centre of Lausanne.",
    )
    state.location_refs = {
        "lausanne": ResolvedLocation(
            label="Lausanne, Vaud, Switzerland",
            latitude=46.5218,
            longitude=6.6327,
            bbox=[6.584, 46.504, 6.721, 46.602],
        )
    }
    buffer = [{"op": "buffer", "distance_km": 5}]

    error = _enclosing_area_buffer_error(
        [square("Vaud", 6.06, 46.19, 7.25, 46.99)], buffer, state
    )
    assert error is not None and "location_ref='lausanne'" in error

    # The place's own boundary, or areas elsewhere, are buffered as asked.
    assert (
        _enclosing_area_buffer_error(
            [square("Lausanne", 6.58, 46.50, 6.72, 46.61)], buffer, state
        )
        is None
    )
    assert (
        _enclosing_area_buffer_error(
            [square("Geneva", 5.95, 46.13, 6.31, 46.37)], buffer, state
        )
        is None
    )
    assert (
        _enclosing_area_buffer_error(
            [square("Vaud", 6.06, 46.19, 7.25, 46.99)],
            [{"op": "buffer", "distance_km": 5, "location_ref": "lausanne"}],
            state,
        )
        is None
    )


###############################################################################
@pytest.mark.parametrize(
    ("longitude", "latitude"),
    [(179.9, 0.0), (-179.9, 10.0), (10.0, 89.9), (0.0, -89.95)],
)
def test_buffers_near_the_antimeridian_and_poles_are_valid_and_local(
    longitude: float, latitude: float
) -> None:
    from shapely.geometry import Point

    buffered = geometry_ops.buffer_km(Point(longitude, latitude), 100.0)
    area_km2, _ = geometry_ops.geodesic_area_perimeter_km(buffered)

    assert buffered.is_valid
    assert area_km2 == pytest.approx(math.pi * 100.0**2, rel=0.02)
    west, south, east, north = buffered.bounds
    assert south >= latitude - 1.0 and north <= latitude + 1.0 or abs(latitude) > 80
    if abs(latitude) < 80:
        # Parts sit on both sides of +-180, not one polygon across the globe.
        assert buffered.geom_type == "MultiPolygon"


###############################################################################
def test_temporal_filter_needs_an_existing_field_and_an_ordered_range() -> None:
    records = [{"latitude": 1.0, "longitude": 2.0, "time": 1_700_000_000_000}]

    _, absent = _apply_operations(
        records, [{"op": "temporal_filter", "start": "2023-01-01T00:00:00Z"}]
    )
    _, reversed_range = _apply_operations(
        records,
        [
            {
                "op": "temporal_filter",
                "field": "time",
                "start": "2024-01-01T00:00:00Z",
                "end": "2023-01-01T00:00:00Z",
            }
        ],
    )
    kept, ok = _apply_operations(
        records,
        [{"op": "temporal_filter", "field": "time", "start": "2023-01-01T00:00:00Z"}],
    )

    assert absent is not None and "timestamp" in absent and "time" in absent
    assert reversed_range is not None and "after" in reversed_range
    assert ok is None and len(kept) == 1


###############################################################################
def test_extent_across_the_antimeridian_stays_small() -> None:
    def points(*longitudes: float) -> list[tuple[float, float, float, float]]:
        return [(item, 60.0, item, 62.0) for item in longitudes]

    assert extent_bbox(points(172.0, -175.0, -150.0)) == [172.0, 60.0, -150.0, 62.0]
    assert extent_bbox(points(-120.0, 10.0, 140.0)) == [-120.0, 60.0, 140.0, 62.0]
    assert extent_bbox([]) is None
    viewport = _viewport_for_bbox(
        _valid_bbox([172.0, 60.0, -150.0, 62.0]) or [],
        ViewportPolicy(center_latitude=0, center_longitude=0, radius_m=1000),
    )
    assert viewport.center_longitude == -169.0
    assert viewport.bbox == [172.0, 60.0, -150.0, 62.0]
    assert _visible_fraction([170.0, 50.0, -140.0, 70.0], viewport.bbox) == 1.0
    assert _visible_fraction([-180.0, 50.0, -140.0, 70.0], viewport.bbox) == 0.789

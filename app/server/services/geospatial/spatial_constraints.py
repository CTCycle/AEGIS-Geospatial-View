"""Shared, provider-neutral spatial scope validation and predicates."""

from __future__ import annotations

import math
from typing import Iterable, cast

from pyproj import Geod


###############################################################################
class SpatialConstraintError(ValueError):
    """Raised when a requested scope or geometry cannot be trusted."""


_GEOD = Geod(ellps="WGS84")


###############################################################################
def validate_point(latitude: object, longitude: object) -> tuple[float, float]:
    """Validate a WGS84 point and return it as (latitude, longitude)."""

    if any(
        not isinstance(item, (int, float)) or isinstance(item, bool)
        for item in (latitude, longitude)
    ):
        raise SpatialConstraintError("Coordinates must be numeric.")
    latitude_value = float(cast(int | float, latitude))
    longitude_value = float(cast(int | float, longitude))
    if not math.isfinite(latitude_value) or not math.isfinite(longitude_value):
        raise SpatialConstraintError("Coordinates must be finite.")
    if not -90 <= latitude_value <= 90 or not -180 <= longitude_value <= 180:
        raise SpatialConstraintError("Coordinates are outside EPSG:4326 bounds.")
    return latitude_value, longitude_value


###############################################################################
def geodesic_distance_m(
    first_latitude: float,
    first_longitude: float,
    second_latitude: float,
    second_longitude: float,
) -> float:
    """Return WGS84 geodesic distance in metres."""

    return geodesic_inverse(
        first_latitude, first_longitude, second_latitude, second_longitude
    )[0]


###############################################################################
def geodesic_inverse(
    first_latitude: float,
    first_longitude: float,
    second_latitude: float,
    second_longitude: float,
) -> tuple[float, float]:
    """Return WGS84 geodesic distance in metres and initial bearing in degrees."""

    first = validate_point(first_latitude, first_longitude)
    second = validate_point(second_latitude, second_longitude)
    azimuth, _back_azimuth, distance = _GEOD.inv(
        first[1], first[0], second[1], second[0]
    )
    return float(distance), float(azimuth) % 360.0


###############################################################################
def _parallel_longitudes(west: float, east: float) -> list[float]:
    """Longitudes from west to east at most one degree apart, wrapping +-180."""

    span = (east - west) % 360.0 if east != west else 0.0
    # 180/-180 are one meridian: a full-width box reads as west == east + 360.
    if span == 0.0 and east - west != 0.0:
        span = 360.0
    steps = max(1, math.ceil(span))
    return [west + span * index / steps for index in range(steps + 1)]


###############################################################################
def parallel_distance_m(latitude: float, west: float, east: float) -> float:
    """Length of a parallel between two longitudes, following the parallel."""

    longitudes = _parallel_longitudes(west, east)
    return float(
        _GEOD.line_length(longitudes, [latitude] * len(longitudes))  # pyright: ignore[reportUnknownMemberType]
    )


###############################################################################
def geodesic_bbox_area_km2(bbox: Iterable[float]) -> float:
    """Return the WGS84 ellipsoidal area of a [west, south, east, north] box.

    A box is bounded by parallels and meridians, not geodesics, so the parallel
    edges are followed in one-degree steps; the longitude span is cut into
    pieces below 180 degrees because a ring cannot close on itself.
    """

    west, south, east, north = (float(value) for value in bbox)
    longitudes = _parallel_longitudes(west, east)
    total = 0.0
    for start in range(0, len(longitudes) - 1, 60):
        piece = longitudes[start : start + 61]
        ring_longitudes = [*piece, *reversed(piece)]
        ring_latitudes = [south] * len(piece) + [north] * len(piece)
        area, _perimeter = _GEOD.polygon_area_perimeter(ring_longitudes, ring_latitudes)
        total += abs(float(area))
    return total / 1_000_000.0

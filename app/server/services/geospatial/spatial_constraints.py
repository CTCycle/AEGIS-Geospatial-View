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
def geodesic_bbox_area_km2(bbox: Iterable[float]) -> float:
    """Return the WGS84 ellipsoidal area of a [west, south, east, north] box."""

    west, south, east, north = (float(value) for value in bbox)
    area, _perimeter = _GEOD.polygon_area_perimeter(
        [west, east, east, west], [south, south, north, north]
    )
    return abs(float(area)) / 1_000_000.0

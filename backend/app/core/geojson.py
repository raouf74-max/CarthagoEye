from __future__ import annotations

import math
from typing import Any


def _validate_position(position: Any) -> bool:
    if not isinstance(position, list) or len(position) < 2:
        return False
    longitude, latitude = position[:2]
    if (
        isinstance(longitude, bool)
        or isinstance(latitude, bool)
        or not isinstance(longitude, (int, float))
        or not isinstance(latitude, (int, float))
        or not math.isfinite(longitude)
        or not math.isfinite(latitude)
    ):
        return False
    return -180 <= longitude <= 180 and -90 <= latitude <= 90


def _validate_polygon(polygon: Any) -> bool:
    if not isinstance(polygon, list) or not polygon:
        return False
    for ring in polygon:
        if not isinstance(ring, list) or len(ring) < 4:
            return False
        if not all(_validate_position(position) for position in ring):
            return False
        if ring[0][:2] != ring[-1][:2]:
            return False
    return True


def validate_geojson_geometry(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("geometry must be a GeoJSON Polygon or MultiPolygon.")
    geometry_type = value.get("type")
    coordinates = value.get("coordinates")
    if geometry_type == "Polygon":
        valid = _validate_polygon(coordinates)
    elif geometry_type == "MultiPolygon":
        valid = (
            isinstance(coordinates, list)
            and bool(coordinates)
            and all(_validate_polygon(polygon) for polygon in coordinates)
        )
    else:
        valid = False
    if not valid:
        raise ValueError(
            "geometry must contain valid WGS 84 Polygon or MultiPolygon coordinates."
        )
    return value

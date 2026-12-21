"""Metric projections for mission-planning geometry.

Persisted mission coordinates remain WGS84 longitude/latitude (SRID 4326).
All planning measurements and topology checks use a local metric projection:
UTM when the complete area fits a single ordinary UTM zone, otherwise a
mission-centred azimuthal equidistant projection. Dateline-spanning polygons
are rejected until the input model can represent wrapped rings explicitly.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

from pyproj import CRS, Transformer
from shapely.geometry import LineString, Point, Polygon
from shapely.ops import transform

LatLonRing = Sequence[tuple[float, float]]


@dataclass(frozen=True, slots=True)
class MetricProjection:
    crs: CRS
    forward: Transformer
    inverse: Transformer

    def project(self, geometry):
        return transform(self.forward.transform, geometry)

    def unproject(self, geometry):
        return transform(self.inverse.transform, geometry)


def metric_projection_for(geometry: Polygon) -> MetricProjection:
    """Choose a metric CRS suited to a WGS84 planning polygon."""
    if geometry.is_empty or geometry.geom_type != "Polygon":
        raise ValueError("planning boundary must be a non-empty polygon")
    min_lon, min_lat, max_lon, max_lat = geometry.bounds
    if max_lon - min_lon > 180:
        raise ValueError("search boundaries crossing the antimeridian are unsupported")

    center = geometry.representative_point()
    center_lon, center_lat = float(center.x), float(center.y)
    min_zone = int((min_lon + 180) // 6) + 1
    max_zone = int((max_lon + 180) // 6) + 1
    if max_lon == 180:
        max_zone = 60

    # UTM has bounded distortion for local operations within one zone. Use a
    # centred azimuthal projection for cross-zone and polar extents.
    ordinary_utm_latitude = min_lat >= -80 and max_lat <= 84
    special_latitude_band = max_lat > 72
    if min_zone == max_zone and ordinary_utm_latitude and not special_latitude_band:
        epsg = (32600 if center_lat >= 0 else 32700) + min_zone
        target = CRS.from_epsg(epsg)
    else:
        target = CRS.from_proj4(
            f"+proj=aeqd +lat_0={center_lat:.12f} +lon_0={center_lon:.12f} "
            "+datum=WGS84 +units=m +no_defs"
        )

    source = CRS.from_epsg(4326)
    return MetricProjection(
        crs=target,
        forward=Transformer.from_crs(source, target, always_xy=True),
        inverse=Transformer.from_crs(target, source, always_xy=True),
    )


def project_ring(points: LatLonRing) -> tuple[Polygon, MetricProjection]:
    """Project a ``[(latitude, longitude), ...]`` ring into metres."""
    geographic = Polygon([(lon, lat) for lat, lon in points])
    projection = metric_projection_for(geographic)
    return projection.project(geographic), projection


def polygon_area_m2(points: LatLonRing) -> float:
    """Area of a WGS84 ring measured in its selected local metric CRS."""
    projected, _ = project_ring(points)
    return float(projected.area)


def path_covered_by(geometry, coordinates: Sequence[tuple[float, float]]) -> bool:
    """Check every waypoint and straight leg in the geometry's coordinate space."""
    if not coordinates:
        return False
    if any(not geometry.covers(Point(x, y)) for x, y in coordinates):
        return False
    return all(
        geometry.covers(LineString([start, end]))
        for start, end in zip(coordinates, coordinates[1:])
    )

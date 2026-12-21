"""Offline tests for projected mission geometry and area-preserving bands."""

from __future__ import annotations

from pyproj import Geod
from shapely.geometry import Polygon, box
from shapely.ops import unary_union

from app.core.geo import polygon_problem
from app.core.planning_geometry import (
    equal_area_bands,
    metric_projection_for,
    path_covered_by,
    polygon_area_m2,
)


def test_ten_hectare_scale_area_uses_metric_measurement() -> None:
    ring = [
        (12.970, 77.590),
        (12.970, 77.620),
        (13.000, 77.620),
        (13.000, 77.590),
    ]
    area = polygon_area_m2(ring)
    geod = Geod(ellps="WGS84")
    lons = [lon for _, lon in ring]
    lats = [lat for lat, _ in ring]
    reference, _ = geod.polygon_area_perimeter(lons, lats)
    assert 90_000 < area < 115_000
    assert abs(area - abs(reference)) / abs(reference) < 0.005


def test_projection_round_trip_preserves_geographic_coordinates() -> None:
    geographic = Polygon([(77.59, 12.97), (77.60, 12.97), (77.60, 12.98), (77.59, 12.98)])
    projection = metric_projection_for(geographic)
    result = projection.unproject(projection.project(geographic))
    assert result.hausdorff_distance(geographic) < 1e-9
    assert projection.crs.is_projected
    assert projection.crs.axis_info[0].unit_name.lower() == "metre"


def test_cross_zone_and_large_polygons_choose_local_azimuthal_projection() -> None:
    cross_zone = Polygon([(-0.1, 10), (0.1, 10), (0.1, 10.1), (-0.1, 10.1)])
    large = box(10, 10, 18, 15)
    assert "+proj=aeqd" in metric_projection_for(cross_zone).crs.to_proj4()
    assert "+proj=aeqd" in metric_projection_for(large).crs.to_proj4()


def test_polygon_validation_handles_concave_invalid_and_self_crossing_rings() -> None:
    concave = [(0, 0), (0, 4), (1, 4), (1, 1), (4, 1), (4, 0)]
    bowtie = [(0, 0), (2, 2), (0, 2), (2, 0)]
    assert polygon_problem(concave) is None
    assert polygon_problem(bowtie) is not None
    assert polygon_problem([(1, 1), (1, 1.000001), (1.000001, 1)]) is None


def test_equal_area_bands_preserve_concave_area_without_overlap() -> None:
    concave = Polygon(
        [(0, 0), (120, 0), (120, 30), (75, 30), (75, 90), (120, 90),
         (120, 120), (0, 120), (0, 90), (45, 90), (45, 30), (0, 30)]
    )
    groups, deviation = equal_area_bands(concave, 2)
    pieces = [piece for group in groups for piece in group]
    assert len(groups) == 2
    assert all(groups)
    assert unary_union(pieces).symmetric_difference(concave).area < 1e-5
    assert sum(piece.area for piece in pieces) - unary_union(pieces).area < 1e-5
    assert deviation / (concave.area / 2) < 0.01


def test_irregular_partition_retains_every_disconnected_component() -> None:
    dumbbell = Polygon(
        [(0, 0), (30, 0), (30, 10), (20, 10), (20, 20), (30, 20),
         (30, 30), (0, 30), (0, 20), (10, 20), (10, 10), (0, 10)]
    )
    groups, _ = equal_area_bands(dumbbell, 2)
    pieces = [piece for group in groups for piece in group]
    assert len(pieces) >= 2
    assert unary_union(pieces).symmetric_difference(dumbbell).area < 1e-5


def test_boundary_touching_partition_preserves_area() -> None:
    square = box(0, 0, 100, 100)
    groups, _ = equal_area_bands(square, 2)
    pieces = [piece for group in groups for piece in group]
    assert all(group for group in groups)
    assert unary_union(pieces).area == square.area
    assert pieces[0].boundary.intersection(pieces[1].boundary).length > 0


def test_route_validation_checks_connecting_segments() -> None:
    concave = Polygon([(0, 0), (10, 0), (10, 10), (6, 10), (6, 4), (4, 4), (4, 10), (0, 10)])
    assert not path_covered_by(concave, [(2, 8), (8, 8)])
    assert path_covered_by(concave, [(2, 8), (2, 2), (8, 2), (8, 8)])


def test_invalid_polygon_is_rejected_by_projection() -> None:
    invalid = Polygon([(0, 0), (2, 2), (0, 2), (2, 0)])
    try:
        projection = metric_projection_for(invalid)
        equal_area_bands(projection.project(invalid), 2)
    except ValueError as exc:
        assert "polygon" in str(exc)
    else:
        raise AssertionError("invalid polygon unexpectedly received a projection")

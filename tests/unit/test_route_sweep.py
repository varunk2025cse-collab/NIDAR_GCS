"""Lawnmower route generation over projected sectors (offline, no database).

Regression: a plain rectangle whose sides are slightly tilted once projected
(any lat/lon rectangle) was refused with "route leaves its sector" because the
legs along its edges missed containment by ~1e-11 m of floating-point error.
"""
from shapely.geometry import LineString, Polygon

from app.core.planning_geometry import path_covered_by
from app.services.search_manager import ROUTE_EDGE_INSET_M, sweep_points

# Sector S2 of the SYNTHETIC — UI TEST ONLY plan, in its UTM metric CRS: the
# northern half of a 1 ha lat/lon square. Its east and west sides are tilted.
TILTED_RECTANGLE = Polygon([
    (609700.6965, 1105628.7228),
    (609600.6206, 1105628.7228),
    (609600.4695, 1105678.553),
    (609700.5444, 1105678.8565),
])

# The same sweep on the unshrunk sector, as generated before the fix.
def _edge_points(shape, spacing):
    min_x, min_y, max_x, max_y = shape.bounds
    points = []
    for i in range(int((max_y - min_y) // spacing) + 1):
        y = min_y + i * spacing
        cut = shape.intersection(LineString([(min_x - 1, y), (max_x + 1, y)]))
        if cut.geom_type != "LineString" or cut.length == 0:
            continue
        coords = list(cut.coords)
        if i % 2:
            coords.reverse()
        points += [coords[0], coords[-1]]
    return points


def test_unshrunk_sweep_reproduces_the_original_failure() -> None:
    # Documents the defect: without the inset the strict check refuses a
    # route over a valid rectangle.
    assert not path_covered_by(TILTED_RECTANGLE, _edge_points(TILTED_RECTANGLE, 20.0))


def test_tilted_rectangle_route_is_inside_the_original_sector() -> None:
    points, rows = sweep_points(TILTED_RECTANGLE, 20.0)
    assert len(points) >= 4
    assert path_covered_by(TILTED_RECTANGLE, points)
    assert len(rows) == len(points)


def test_every_waypoint_is_strictly_inside_by_the_inset() -> None:
    points, _ = sweep_points(TILTED_RECTANGLE, 20.0)
    from shapely.geometry import Point

    for x, y in points:
        assert TILTED_RECTANGLE.exterior.distance(Point(x, y)) >= ROUTE_EDGE_INSET_M * 0.99


def test_edge_rows_are_kept_one_inset_inside() -> None:
    # An axis-aligned sector's bottom (y=0) and top (y=100) rows lie on its
    # own edges. They are moved 1 cm inward, not dropped, so the strip along
    # each edge is still searched.
    square = Polygon([(0, 0), (100, 0), (100, 100), (0, 100)])
    points, rows = sweep_points(square, 25.0)
    assert rows == [0, 0, 1, 1, 2, 2, 3, 3, 4, 4]
    ys = sorted({round(y, 4) for _, y in points})
    assert ys == [0.01, 25.0, 50.0, 75.0, 99.99]
    # Boustrophedon: consecutive rows run in opposite directions.
    assert points[0][0] < points[1][0]
    assert points[2][0] > points[3][0]
    assert path_covered_by(square, points)


def test_route_across_a_notch_is_still_refused() -> None:
    # The containment check itself is unchanged: a U-shaped sector whose
    # sweep would jump across the notch must still be refused.
    u_shape = Polygon([
        (0, 0), (100, 0), (100, 100), (60, 100), (60, 40), (40, 40), (40, 100), (0, 100),
    ])
    points, _ = sweep_points(u_shape, 20.0)
    assert not path_covered_by(u_shape, points)


def test_sector_thinner_than_the_inset_produces_no_points() -> None:
    sliver = Polygon([(0, 0), (100, 0), (100, 0.015), (0, 0.015)])
    points, rows = sweep_points(sliver, 20.0)
    assert points == [] and rows == []

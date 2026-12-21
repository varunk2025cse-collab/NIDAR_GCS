"""Offline mission-boundary import: KML, GeoJSON and CSV.

Every fixture here is synthetic (a ~100 m square near 11.23 N 77.12 E); none
is competition data. The rule under test: a valid file is accepted with its
area and CRS reported, and an ambiguous or broken file is refused with a
reason -- never repaired into something that merely looks valid.
"""

from __future__ import annotations

import json

import pytest

from app.core.mission_import import (
    MAX_IMPORT_BYTES,
    CsvMapping,
    ImportFormat,
    import_boundary,
)

# (lat, lon) corners of a ~100 m x ~100 m square.
SQ = [(11.2300, 77.1200), (11.2300, 77.1209), (11.2309, 77.1209), (11.2309, 77.1200)]
BOWTIE = [SQ[0], SQ[2], SQ[1], SQ[3]]


def _geojson_polygon(ring, *, close=True, extra=None) -> bytes:
    coords = [[lon, lat] for lat, lon in ring] + ([[ring[0][1], ring[0][0]]] if close else [])
    feature = {"type": "Feature", "properties": {"name": "Search area"},
               "geometry": {"type": "Polygon", "coordinates": [coords]}}
    features = [feature, *(extra or [])]
    return json.dumps({"type": "FeatureCollection", "features": features}).encode()


def _kml(ring, *, launch=None, close=True, hole=False) -> bytes:
    pts = [*ring, ring[0]] if close else ring
    coords = " ".join(f"{lon},{lat},0" for lat, lon in pts)
    inner = (
        "<innerBoundaryIs><LinearRing><coordinates>"
        "77.1202,11.2302 77.1204,11.2302 77.1204,11.2304 77.1202,11.2302"
        "</coordinates></LinearRing></innerBoundaryIs>"
        if hole else ""
    )
    launch_pm = (
        f"<Placemark><name>Launch</name><Point><coordinates>{launch[1]},{launch[0]}"
        "</coordinates></Point></Placemark>"
        if launch else ""
    )
    return (
        '<?xml version="1.0" encoding="UTF-8"?><kml xmlns="http://www.opengis.net/kml/2.2">'
        "<Document><Placemark><name>Area</name><Polygon><outerBoundaryIs><LinearRing>"
        f"<coordinates>{coords}</coordinates></LinearRing></outerBoundaryIs>{inner}</Polygon>"
        f"</Placemark>{launch_pm}</Document></kml>"
    ).encode()


def _codes(issues) -> list[str]:
    return [i.code for i in issues]


# --- valid files ----------------------------------------------------------
def test_valid_geojson_is_accepted_with_area_and_crs() -> None:
    r = import_boundary(_geojson_polygon(SQ), "area.geojson")
    assert r.valid and r.format is ImportFormat.GEOJSON
    assert r.boundary == SQ
    assert 9_000 < r.area_m2 < 11_000
    assert "EPSG:4326" in r.crs["input"]
    assert r.planning_crs and "UTM" in r.planning_crs
    assert len(r.sha256) == 64


def test_valid_kml_with_named_launch_point() -> None:
    r = import_boundary(_kml(SQ, launch=(11.2304, 77.1204)), "area.kml")
    assert r.valid and r.format is ImportFormat.KML
    assert r.launch_point == (11.2304, 77.1204)
    assert "ALTITUDE_IGNORED" in _codes(r.warnings)
    assert "LAUNCH_OUTSIDE_AREA" not in _codes(r.warnings)


def test_launch_point_outside_area_is_reported_not_refused() -> None:
    r = import_boundary(_kml(SQ, launch=(11.2290, 77.1190)), "area.kml")
    assert r.valid
    assert "LAUNCH_OUTSIDE_AREA" in _codes(r.warnings)


def test_valid_csv_with_explicit_mapping() -> None:
    body = "seq,Lat,Lon\n" + "".join(f"{i},{la},{lo}\n" for i, (la, lo) in enumerate(SQ))
    r = import_boundary(body.encode(), "area.csv", csv_mapping=CsvMapping("lat", "lon"))
    assert r.valid and r.boundary == SQ
    assert "RING_CLOSED" in _codes(r.warnings)


def test_csv_role_column_separates_launch_point() -> None:
    rows = "".join(f"boundary,{la},{lo}\n" for la, lo in SQ) + "home,11.2304,77.1204\n"
    r = import_boundary(("role,lat,lon\n" + rows).encode(), "area.csv",
                        csv_mapping=CsvMapping("lat", "lon", "role"))
    assert r.valid and r.launch_point == (11.2304, 77.1204)


def test_area_above_competition_size_is_a_warning() -> None:
    big = [(11.23, 77.12), (11.23, 77.125), (11.235, 77.125), (11.235, 77.12)]
    r = import_boundary(_geojson_polygon(big), "big.geojson")
    assert r.valid and "AREA_ABOVE_COMPETITION_SIZE" in _codes(r.warnings)


def test_repeated_consecutive_vertex_is_removed_and_reported() -> None:
    ring = [SQ[0], SQ[1], SQ[1], SQ[2], SQ[3]]
    r = import_boundary(_geojson_polygon(ring), "dup.geojson")
    assert r.valid and r.boundary == SQ
    assert "DUPLICATE_VERTEX_REMOVED" in _codes(r.warnings)


# --- refused files --------------------------------------------------------
def test_invalid_coordinates_are_refused() -> None:
    bad = [(91.0, 77.12), *SQ[1:]]
    r = import_boundary(_geojson_polygon(bad), "bad.geojson")
    assert not r.valid and "COORDINATE_OUT_OF_RANGE" in _codes(r.errors)


def test_self_intersecting_polygon_is_refused() -> None:
    r = import_boundary(_geojson_polygon(BOWTIE), "bowtie.geojson")
    assert not r.valid and "SELF_INTERSECTION" in _codes(r.errors)


@pytest.mark.parametrize("maker,name", [(_geojson_polygon, "open.geojson"), (_kml, "open.kml")])
def test_open_ring_is_refused_not_closed(maker, name) -> None:
    r = import_boundary(maker(SQ, close=False), name)
    assert not r.valid and "RING_NOT_CLOSED" in _codes(r.errors)
    assert r.boundary is None


def test_empty_geometry_is_refused() -> None:
    doc = {"type": "FeatureCollection", "features": [
        {"type": "Feature", "properties": {}, "geometry": {"type": "Polygon", "coordinates": []}},
    ]}
    r = import_boundary(json.dumps(doc).encode(), "empty.geojson")
    assert not r.valid and "EMPTY_GEOMETRY" in _codes(r.errors)


def test_empty_file_is_refused() -> None:
    assert "EMPTY_FILE" in _codes(import_boundary(b"", "a.geojson").errors)


def test_collinear_points_are_refused() -> None:
    line = [(11.23, 77.12), (11.231, 77.12), (11.232, 77.12)]
    r = import_boundary(_geojson_polygon(line), "line.geojson")
    assert not r.valid


def test_multiple_polygons_are_refused_as_ambiguous() -> None:
    second = json.loads(_geojson_polygon(SQ))["features"][0]
    r = import_boundary(_geojson_polygon(SQ, extra=[second]), "two.geojson")
    assert not r.valid and "MULTIPLE_POLYGONS" in _codes(r.errors)


def test_polygon_with_hole_is_refused() -> None:
    r = import_boundary(_kml(SQ, hole=True), "hole.kml")
    assert not r.valid and "HOLES_UNSUPPORTED" in _codes(r.errors)


def test_non_wgs84_crs_is_refused() -> None:
    doc = json.loads(_geojson_polygon(SQ))
    doc["crs"] = {"type": "name", "properties": {"name": "urn:ogc:def:crs:EPSG::32643"}}
    r = import_boundary(json.dumps(doc).encode(), "utm.geojson")
    assert not r.valid and "UNSUPPORTED_CRS" in _codes(r.errors)


@pytest.mark.parametrize("name", ["area.shp", "area.kmz", "area.txt", "area"])
def test_unsupported_files_are_refused(name) -> None:
    r = import_boundary(b"anything", name)
    assert not r.valid and "UNSUPPORTED_FORMAT" in _codes(r.errors)


def test_oversized_file_is_refused_before_parsing() -> None:
    r = import_boundary(b" " * (MAX_IMPORT_BYTES + 1), "big.geojson")
    assert not r.valid and _codes(r.errors) == ["FILE_TOO_LARGE"]


def test_csv_without_mapping_lists_columns() -> None:
    r = import_boundary(b"y,x\n11.23,77.12\n", "a.csv")
    assert not r.valid and "CSV_MAPPING_REQUIRED" in _codes(r.errors)
    assert "y, x" in r.errors[0].message


def test_csv_non_numeric_row_is_refused() -> None:
    r = import_boundary(b"lat,lon\n11.23,abc\n", "a.csv", csv_mapping=CsvMapping("lat", "lon"))
    assert not r.valid and "BAD_COORDINATE" in _codes(r.errors)


def test_kml_entity_declarations_are_refused() -> None:
    evil = (b'<?xml version="1.0"?><!DOCTYPE kml [<!ENTITY a "aaaa">]>'
            b"<kml><Document></Document></kml>")
    r = import_boundary(evil, "evil.kml")
    assert not r.valid and "UNSAFE_XML" in _codes(r.errors)


def test_malformed_json_is_refused() -> None:
    r = import_boundary(b"{not json", "a.geojson")
    assert not r.valid and "MALFORMED_FILE" in _codes(r.errors)


def test_two_launch_points_are_refused() -> None:
    launch = {"type": "Feature", "properties": {"role": "launch"},
              "geometry": {"type": "Point", "coordinates": [77.1204, 11.2304]}}
    r = import_boundary(_geojson_polygon(SQ, extra=[launch, launch]), "a.geojson")
    assert not r.valid and "MULTIPLE_LAUNCH_POINTS" in _codes(r.errors)


def test_import_is_deterministic() -> None:
    data = _geojson_polygon(SQ)
    first = import_boundary(data, "a.geojson").as_dict()
    assert first == import_boundary(data, "a.geojson").as_dict()

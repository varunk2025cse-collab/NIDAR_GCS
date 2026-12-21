"""Offline import of an organiser-provided mission boundary file.

Pure parsing and validation: no I/O, no database, no network. The result says
exactly what was found, what was rejected and why, and what (if anything) was
normalised. An ambiguous file is rejected rather than guessed at:

* more than one polygon -> rejected (which one is the search area?)
* a polygon with holes  -> rejected (dropping a hole would search a no-fly area)
* an open GeoJSON/KML ring -> rejected (the formats require closed rings)
* a non-WGS84 CRS -> rejected (no silent reprojection of an unknown datum)

Only unambiguous normalisations are applied, and each is reported as a
warning: removal of a repeated consecutive vertex, dropping altitudes, and
closing a CSV vertex list (CSV has no closing-vertex convention).

Supported formats: KML, GeoJSON and CSV with an explicit column mapping. A new
format is a new ``_parse_<format>`` function returning ``_Parsed``; the shared
validation in :func:`_validate` is applied to every format.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from app.core.geo import haversine_m, is_valid_coordinate, point_in_polygon, polygon_problem

MAX_IMPORT_BYTES = 1_048_576
MAX_BOUNDARY_VERTICES = 500
# NIDAR 2026-27 RescueSwarm search area as stated in the project brief
# (up to 10 hectares). Exceeding it is reported, not refused: the organiser's
# file is the authority on the day.
COMPETITION_MAX_AREA_M2 = 100_000.0
MIN_PLAUSIBLE_AREA_M2 = 100.0

LAUNCH_NAMES = re.compile(r"\b(launch|home|takeoff|take-off|recovery|landing)\b", re.IGNORECASE)

LatLon = tuple[float, float]


class ImportFormat(StrEnum):
    KML = "KML"
    GEOJSON = "GEOJSON"
    CSV = "CSV"


_EXTENSIONS: dict[str, ImportFormat] = {
    ".kml": ImportFormat.KML,
    ".geojson": ImportFormat.GEOJSON,
    ".json": ImportFormat.GEOJSON,
    ".csv": ImportFormat.CSV,
}

WGS84_CRS = {
    "input": "WGS 84 geographic coordinates (EPSG:4326), decimal degrees",
    "axis_order": "longitude, latitude",
}


@dataclass(frozen=True, slots=True)
class ImportIssue:
    code: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}


@dataclass(frozen=True, slots=True)
class CsvMapping:
    latitude: str
    longitude: str
    role: str | None = None


@dataclass(slots=True)
class BoundaryImport:
    filename: str
    size_bytes: int
    sha256: str
    format: ImportFormat | None = None
    boundary: list[LatLon] | None = None
    launch_point: LatLon | None = None
    area_m2: float | None = None
    crs: dict[str, str] = field(default_factory=dict)
    planning_crs: str | None = None
    errors: list[ImportIssue] = field(default_factory=list)
    warnings: list[ImportIssue] = field(default_factory=list)

    @property
    def valid(self) -> bool:
        return not self.errors and self.boundary is not None

    def as_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "filename": self.filename,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "format": str(self.format) if self.format else None,
            "boundary": (
                [{"latitude": la, "longitude": lo} for la, lo in self.boundary]
                if self.boundary
                else None
            ),
            "launch_point": (
                {"latitude": self.launch_point[0], "longitude": self.launch_point[1]}
                if self.launch_point
                else None
            ),
            "area_m2": self.area_m2,
            "crs": self.crs,
            "planning_crs": self.planning_crs,
            "errors": [e.as_dict() for e in self.errors],
            "warnings": [w.as_dict() for w in self.warnings],
        }


class _Reject(Exception):
    """A format-level failure that stops parsing."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.issue = ImportIssue(code, message)


@dataclass(slots=True)
class _Parsed:
    # Each ring as written in the file, (lat, lon), closing vertex included
    # when the format has one.
    polygons: list[list[LatLon]] = field(default_factory=list)
    launch_points: list[LatLon] = field(default_factory=list)
    # Format closes rings explicitly; an open ring is then an error.
    closed_rings_required: bool = True
    warnings: list[ImportIssue] = field(default_factory=list)


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------
def import_boundary(
    data: bytes,
    filename: str,
    *,
    fmt: ImportFormat | str | None = None,
    csv_mapping: CsvMapping | None = None,
) -> BoundaryImport:
    result = BoundaryImport(
        filename=filename[:255],
        size_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
    )
    if len(data) == 0:
        result.errors.append(ImportIssue("EMPTY_FILE", "The file is empty."))
        return result
    if len(data) > MAX_IMPORT_BYTES:
        result.errors.append(ImportIssue(
            "FILE_TOO_LARGE",
            f"The file is {len(data)} bytes; the limit is {MAX_IMPORT_BYTES} bytes.",
        ))
        return result

    try:
        result.format = _resolve_format(filename, fmt)
        text = _decode(data)
        parser: Callable[..., _Parsed] = {
            ImportFormat.KML: _parse_kml,
            ImportFormat.GEOJSON: _parse_geojson,
            ImportFormat.CSV: lambda t: _parse_csv(t, csv_mapping),
        }[result.format]
        parsed = parser(text)
    except _Reject as exc:
        result.errors.append(exc.issue)
        return result

    result.crs = dict(WGS84_CRS)
    result.warnings.extend(parsed.warnings)
    _validate(parsed, result)
    return result


def _resolve_format(filename: str, fmt: ImportFormat | str | None) -> ImportFormat:
    if fmt:
        try:
            return ImportFormat(str(fmt).upper())
        except ValueError as exc:
            raise _Reject(
                "UNSUPPORTED_FORMAT",
                f"Format {fmt!r} is not supported; use KML, GEOJSON or CSV.",
            ) from exc
    lower = filename.lower()
    if lower.endswith(".kmz"):
        raise _Reject(
            "UNSUPPORTED_FORMAT",
            "KMZ (zipped KML) is not supported yet; unzip it and import the .kml inside.",
        )
    for ext, found in _EXTENSIONS.items():
        if lower.endswith(ext):
            return found
    raise _Reject(
        "UNSUPPORTED_FORMAT",
        "Unrecognised file type; expected .kml, .geojson, .json or .csv.",
    )


def _decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise _Reject("NOT_TEXT", "The file is not UTF-8 text.") from exc


# ---------------------------------------------------------------------------
# KML
# ---------------------------------------------------------------------------
def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _parse_kml_coordinates(
    text: str | None, where: str, warnings: list[ImportIssue]
) -> list[LatLon]:
    points: list[LatLon] = []
    altitude_seen = False
    for token in (text or "").split():
        parts = token.split(",")
        if len(parts) not in (2, 3):
            raise _Reject(
                "BAD_COORDINATE",
                f"{where}: {token!r} is not 'longitude,latitude[,altitude]'.",
            )
        try:
            lon, lat = float(parts[0]), float(parts[1])
        except ValueError as exc:
            raise _Reject("BAD_COORDINATE", f"{where}: {token!r} is not numeric.") from exc
        if len(parts) == 3:
            altitude_seen = True
        points.append((lat, lon))
    if altitude_seen:
        warnings.append(ImportIssue(
            "ALTITUDE_IGNORED",
            f"{where}: altitudes in the file are ignored; search altitude is set in the plan.",
        ))
    return points


def _parse_kml(text: str) -> _Parsed:
    # Entity declarations are never needed in a mission boundary and are the
    # vector for entity-expansion attacks; refuse them outright.
    if re.search(r"<!(DOCTYPE|ENTITY)", text, re.IGNORECASE):
        raise _Reject("UNSAFE_XML", "KML with a DOCTYPE or ENTITY declaration is refused.")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise _Reject("MALFORMED_FILE", f"The KML is not well-formed XML: {exc}.") from exc
    if _local(root.tag) != "kml":
        raise _Reject("MALFORMED_FILE", "The XML root element is not <kml>.")

    parsed = _Parsed()
    ignored_points = 0
    placemarks = [el for el in root.iter() if _local(el.tag) == "Placemark"]
    if not placemarks:
        raise _Reject("NO_POLYGON", "The KML contains no Placemark.")
    for index, placemark in enumerate(placemarks, start=1):
        name = next((el.text or "" for el in placemark if _local(el.tag) == "name"), "")
        label = f"Placemark {index}" + (f" ({name.strip()})" if name.strip() else "")
        for el in placemark.iter():
            kind = _local(el.tag)
            if kind == "Polygon":
                if any(_local(child.tag) == "innerBoundaryIs" for child in el):
                    raise _Reject(
                        "HOLES_UNSUPPORTED",
                        f"{label}: the polygon has inner boundaries (holes); "
                        "they cannot be dropped safely and are not supported.",
                    )
                outer = [c for c in el.iter() if _local(c.tag) == "outerBoundaryIs"]
                coords = [c for o in outer for c in o.iter() if _local(c.tag) == "coordinates"]
                if len(coords) != 1:
                    raise _Reject("MALFORMED_FILE", f"{label}: polygon has no single outer ring.")
                parsed.polygons.append(
                    _parse_kml_coordinates(coords[0].text, label, parsed.warnings)
                )
            elif kind == "Point":
                coords = [c for c in el if _local(c.tag) == "coordinates"]
                text_ = coords[0].text if coords else ""
                pts = _parse_kml_coordinates(text_, label, parsed.warnings)
                if len(pts) != 1:
                    raise _Reject(
                        "BAD_COORDINATE", f"{label}: a Point needs exactly one coordinate."
                    )
                if LAUNCH_NAMES.search(name):
                    parsed.launch_points.append(pts[0])
                else:
                    ignored_points += 1
            elif kind in ("LineString", "LinearRing") and not _inside_polygon(placemark, el):
                parsed.warnings.append(ImportIssue(
                    "GEOMETRY_IGNORED", f"{label}: a {kind} is not a boundary and was ignored.",
                ))
    if ignored_points:
        parsed.warnings.append(ImportIssue(
            "POINTS_IGNORED",
            f"{ignored_points} point(s) without a launch/home/recovery name were ignored.",
        ))
    return parsed


def _inside_polygon(placemark: ET.Element, target: ET.Element) -> bool:
    return any(
        target is node
        for poly in placemark.iter()
        if _local(poly.tag) == "Polygon"
        for node in poly.iter()
    )


# ---------------------------------------------------------------------------
# GeoJSON (RFC 7946)
# ---------------------------------------------------------------------------
_ACCEPTED_CRS = {
    "urn:ogc:def:crs:ogc:1.3:crs84",
    "urn:ogc:def:crs:epsg::4326",
    "epsg:4326",
}


def _parse_geojson(text: str) -> _Parsed:
    try:
        doc = json.loads(text)
    except json.JSONDecodeError as exc:
        raise _Reject("MALFORMED_FILE", f"The GeoJSON is not valid JSON: {exc.msg}.") from exc
    if not isinstance(doc, dict) or "type" not in doc:
        raise _Reject("MALFORMED_FILE", "The GeoJSON has no 'type' member.")
    _check_geojson_crs(doc)

    parsed = _Parsed()
    ignored_points = 0

    def position(p: Any, where: str) -> LatLon:
        if (
            not isinstance(p, list)
            or len(p) < 2
            or not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in p[:2])
        ):
            raise _Reject("BAD_COORDINATE", f"{where}: {p!r} is not [longitude, latitude].")
        if len(p) > 2 and not any(w.code == "ALTITUDE_IGNORED" for w in parsed.warnings):
            parsed.warnings.append(ImportIssue(
                "ALTITUDE_IGNORED",
                "Altitudes in the file are ignored; search altitude is set in the plan.",
            ))
        return (float(p[1]), float(p[0]))

    def polygon(coords: Any, where: str) -> None:
        if not isinstance(coords, list) or not coords:
            raise _Reject("EMPTY_GEOMETRY", f"{where}: the polygon has no rings.")
        if len(coords) > 1:
            raise _Reject(
                "HOLES_UNSUPPORTED",
                f"{where}: the polygon has interior rings (holes); "
                "they cannot be dropped safely and are not supported.",
            )
        ring = coords[0]
        if not isinstance(ring, list):
            raise _Reject("MALFORMED_FILE", f"{where}: the ring is not a list of positions.")
        parsed.polygons.append([position(p, where) for p in ring])

    def geometry(geom: Any, name: str, where: str) -> None:
        nonlocal ignored_points
        if geom is None:
            raise _Reject("EMPTY_GEOMETRY", f"{where}: the feature has no geometry.")
        kind = geom.get("type") if isinstance(geom, dict) else None
        coords = geom.get("coordinates") if isinstance(geom, dict) else None
        if kind == "Polygon":
            polygon(coords, where)
        elif kind == "MultiPolygon":
            if not isinstance(coords, list) or not coords:
                raise _Reject("EMPTY_GEOMETRY", f"{where}: the MultiPolygon is empty.")
            if len(coords) == 1:
                parsed.warnings.append(ImportIssue(
                    "SINGLE_MEMBER_MULTIPOLYGON",
                    f"{where}: a MultiPolygon with one member was read as a Polygon.",
                ))
            for member in coords:
                polygon(member, where)
        elif kind == "Point":
            pt = position(coords, where)
            if LAUNCH_NAMES.search(name):
                parsed.launch_points.append(pt)
            else:
                ignored_points += 1
        elif kind == "GeometryCollection":
            for g in geom.get("geometries") or []:
                geometry(g, name, where)
        else:
            parsed.warnings.append(ImportIssue(
                "GEOMETRY_IGNORED", f"{where}: a {kind} is not a boundary and was ignored.",
            ))

    def feature(feat: Any, where: str) -> None:
        if not isinstance(feat, dict) or feat.get("type") != "Feature":
            raise _Reject("MALFORMED_FILE", f"{where}: not a GeoJSON Feature.")
        props = feat.get("properties") or {}
        name = " ".join(
            str(props[k]) for k in ("role", "name", "type", "kind") if k in props and props[k]
        )
        geometry(feat.get("geometry"), name, where + (f" ({name})" if name else ""))

    kind = doc["type"]
    if kind == "FeatureCollection":
        features = doc.get("features")
        if not isinstance(features, list) or not features:
            raise _Reject("EMPTY_GEOMETRY", "The FeatureCollection has no features.")
        for i, feat in enumerate(features, start=1):
            feature(feat, f"Feature {i}")
    elif kind == "Feature":
        feature(doc, "Feature")
    else:
        geometry(doc, "", "Geometry")
    if ignored_points:
        parsed.warnings.append(ImportIssue(
            "POINTS_IGNORED",
            f"{ignored_points} point(s) without a launch/home/recovery role were ignored.",
        ))
    return parsed


def _check_geojson_crs(doc: dict[str, Any]) -> None:
    crs = doc.get("crs")
    if crs is None:
        return
    name = None
    if isinstance(crs, dict):
        name = (crs.get("properties") or {}).get("name")
    if not isinstance(name, str) or name.strip().lower() not in _ACCEPTED_CRS:
        raise _Reject(
            "UNSUPPORTED_CRS",
            f"The file declares CRS {name!r}. Only WGS 84 (CRS84 / EPSG:4326) is "
            "accepted; reprojecting an unknown datum could move the boundary.",
        )


# ---------------------------------------------------------------------------
# CSV (explicit column mapping)
# ---------------------------------------------------------------------------
def _parse_csv(text: str, mapping: CsvMapping | None) -> _Parsed:
    reader = csv.DictReader(io.StringIO(text))
    header = [h.strip() for h in (reader.fieldnames or [])]
    if not header:
        raise _Reject("MALFORMED_FILE", "The CSV has no header row.")
    if mapping is None:
        raise _Reject(
            "CSV_MAPPING_REQUIRED",
            "Choose which columns hold latitude and longitude. Columns found: "
            + ", ".join(header) + ".",
        )
    lookup = {h.lower(): h for h in header}
    lat_col = lookup.get(mapping.latitude.strip().lower())
    lon_col = lookup.get(mapping.longitude.strip().lower())
    role_col = lookup.get(mapping.role.strip().lower()) if mapping.role else None
    missing = [
        name
        for name, col in (
            (mapping.latitude, lat_col),
            (mapping.longitude, lon_col),
            *(((mapping.role, role_col),) if mapping.role else ()),
        )
        if col is None
    ]
    if missing:
        raise _Reject(
            "CSV_COLUMN_MISSING",
            f"Column(s) {', '.join(missing)} not in the header ({', '.join(header)}).",
        )
    if lat_col == lon_col:
        raise _Reject("CSV_MAPPING_INVALID", "Latitude and longitude must be different columns.")

    parsed = _Parsed(closed_rings_required=False)
    ring: list[LatLon] = []
    for line_no, raw in enumerate(reader, start=2):
        row = {(k or "").strip(): (v or "").strip() for k, v in raw.items()}
        if not any(row.values()):
            continue
        try:
            point = (float(row[lat_col]), float(row[lon_col]))  # type: ignore[index]
        except (TypeError, ValueError) as exc:
            raise _Reject(
                "BAD_COORDINATE", f"Line {line_no}: latitude/longitude are not numeric."
            ) from exc
        role = (row.get(role_col) or "boundary").lower() if role_col else "boundary"
        if LAUNCH_NAMES.search(role):
            parsed.launch_points.append(point)
        elif role in ("boundary", "vertex", "area", "search", "search_area", ""):
            ring.append(point)
        else:
            raise _Reject(
                "CSV_ROLE_UNKNOWN",
                f"Line {line_no}: role {role!r} is neither a boundary vertex nor launch/home.",
            )
    if ring:
        parsed.polygons.append(ring)
    return parsed


# ---------------------------------------------------------------------------
# shared validation
# ---------------------------------------------------------------------------
def _validate(parsed: _Parsed, result: BoundaryImport) -> None:
    if not parsed.polygons:
        result.errors.append(ImportIssue("NO_POLYGON", "No search-area polygon was found."))
        return
    if len(parsed.polygons) > 1:
        identical = len({tuple(_open(p)) for p in parsed.polygons}) == 1
        result.errors.append(ImportIssue(
            "MULTIPLE_POLYGONS",
            f"The file contains {len(parsed.polygons)} polygons"
            + (" (identical duplicates)" if identical else "")
            + "; exactly one search-area boundary is required. Remove the others.",
        ))
        return
    if len(parsed.launch_points) > 1:
        result.errors.append(ImportIssue(
            "MULTIPLE_LAUNCH_POINTS",
            f"{len(parsed.launch_points)} launch/home points found; at most one is allowed.",
        ))
        return

    ring = parsed.polygons[0]
    if not ring:
        result.errors.append(ImportIssue("EMPTY_GEOMETRY", "The polygon has no coordinates."))
        return

    for i, (lat, lon) in enumerate(ring, start=1):
        if not is_valid_coordinate(lat, lon):
            result.errors.append(ImportIssue(
                "COORDINATE_OUT_OF_RANGE",
                f"Vertex {i}: latitude {lat}, longitude {lon} is outside the valid range "
                "(latitude -90..90, longitude -180..180).",
            ))
    if result.errors:
        return

    closed = len(ring) > 1 and ring[0] == ring[-1]
    if parsed.closed_rings_required:
        if not closed:
            result.errors.append(ImportIssue(
                "RING_NOT_CLOSED",
                "The polygon ring is not closed (first and last positions differ). The "
                "format requires a closed ring, so the file may be truncated.",
            ))
            return
    elif not closed:
        result.warnings.append(ImportIssue(
            "RING_CLOSED",
            "The CSV vertex list was closed from the last vertex back to the first.",
        ))

    vertices = _open(ring)
    deduped: list[LatLon] = []
    for p in vertices:
        if deduped and deduped[-1] == p:
            continue
        deduped.append(p)
    if len(deduped) > 1 and deduped[0] == deduped[-1]:
        deduped.pop()
    if len(deduped) != len(vertices):
        result.warnings.append(ImportIssue(
            "DUPLICATE_VERTEX_REMOVED",
            f"{len(vertices) - len(deduped)} repeated consecutive vertex(es) removed.",
        ))
    if len(set(deduped)) != len(deduped):
        result.errors.append(ImportIssue(
            "REPEATED_VERTEX",
            "A vertex appears twice in non-adjacent positions; the boundary touches "
            "itself and has no single well-defined inside.",
        ))
        return
    if len(deduped) > MAX_BOUNDARY_VERTICES:
        result.errors.append(ImportIssue(
            "TOO_MANY_VERTICES",
            f"{len(deduped)} vertices; at most {MAX_BOUNDARY_VERTICES} are supported.",
        ))
        return

    problem = polygon_problem(deduped)
    if problem:
        code = "SELF_INTERSECTION" if "cross" in problem else "DEGENERATE_POLYGON"
        result.errors.append(ImportIssue(code, problem[0].upper() + problem[1:] + "."))
        return

    from app.core.planning_geometry import polygon_area_m2, project_ring

    area = polygon_area_m2(deduped)
    # polygon_problem's own collinearity test compares a projected area with
    # exactly zero, which floating-point projection rarely produces; refuse
    # an effectively zero-area ring here regardless.
    if area < 1.0:
        result.errors.append(ImportIssue(
            "DEGENERATE_POLYGON", "The polygon has no area; its points are collinear.",
        ))
        return
    _, projection = project_ring(deduped)
    result.boundary = deduped
    result.area_m2 = round(area, 1)
    result.planning_crs = projection.crs.name
    if area > COMPETITION_MAX_AREA_M2:
        result.warnings.append(ImportIssue(
            "AREA_ABOVE_COMPETITION_SIZE",
            f"Area {area / 10_000:.2f} ha is above the 10 ha competition search area.",
        ))
    if area < MIN_PLAUSIBLE_AREA_M2:
        result.warnings.append(ImportIssue(
            "AREA_VERY_SMALL",
            f"Area {area:.0f} m² is unusually small; check the coordinate order.",
        ))

    if parsed.launch_points:
        lat, lon = parsed.launch_points[0]
        if not is_valid_coordinate(lat, lon):
            result.errors.append(ImportIssue(
                "COORDINATE_OUT_OF_RANGE",
                f"Launch point {lat}, {lon} is outside the valid coordinate range.",
            ))
            result.boundary = None
            return
        result.launch_point = (lat, lon)
        if not point_in_polygon(lat, lon, deduped):
            nearest = min(haversine_m(lat, lon, a, b) for a, b in deduped)
            result.warnings.append(ImportIssue(
                "LAUNCH_OUTSIDE_AREA",
                f"The launch point is outside the search area (about {nearest:.0f} m from "
                "the nearest boundary vertex). Confirm this matches the site layout.",
            ))


def _open(ring: list[LatLon]) -> list[LatLon]:
    return ring[:-1] if len(ring) > 1 and ring[0] == ring[-1] else list(ring)

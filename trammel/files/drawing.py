"""Measuring a flat DXF drawing for cutting (0.12.1): what a laser, plasma or
router would cut from it.

Every line, arc, circle, polyline, ellipse and spline in the model space (and in
the blocks it places) is followed as a path. Paths that meet end to end are
joined, so an outline drawn as separate lines and arcs is one loop. From those:

* the cut length: every path's length;
* pierces: one for each closed loop, and one for each open path left over;
* outlines and holes: a loop inside an odd number of others is a hole, so a
  drawing of several parts gives each its outline;
* the area: the outlines' area less their holes';
* the size: the drawing's extents.

Lengths and areas are in millimeters. A drawing says its unit in $INSUNITS; one
that doesn't is read in the unit the caller gives (the shop's), and says so.
Text, dimensions and hatches aren't cut, so they're left out.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass
from pathlib import Path

#: $INSUNITS codes, in millimeters.
INSUNITS = {1: ("in", 25.4), 2: ("ft", 304.8), 4: ("mm", 1.0), 5: ("cm", 10.0), 6: ("m", 1000.0)}
UNIT_MM = {"in": 25.4, "ft": 304.8, "mm": 1.0, "cm": 10.0, "m": 1000.0}

#: What's cut. Everything else (text, dimensions, hatches, points) isn't.
CUT = {"LINE", "ARC", "CIRCLE", "LWPOLYLINE", "POLYLINE", "ELLIPSE", "SPLINE"}

#: More than this many paths is a drawing too busy to measure here.
MAX_PATHS = 20000


@dataclass
class Measure:
    unit: str  # what the drawing is in: in, mm, …
    declared: bool  # whether the drawing said so
    size: list  # [width, height], mm
    cut_length: float  # mm
    pierces: int
    outlines: int
    holes: int
    open_paths: int
    area: float  # mm²

    def as_dict(self) -> dict:
        return asdict(self)


class Unmeasurable(ValueError):
    pass


def measure(path: Path, default_unit: str = "in") -> Measure:
    """Measure the DXF at `path`. Raises Unmeasurable when there's nothing to cut."""
    import logging

    from ezdxf import recover

    logging.getLogger("ezdxf").setLevel(logging.WARNING)
    try:
        doc, _auditor = recover.readfile(str(path))
    except Exception as exc:  # noqa: BLE001 — any unreadable file is the same to the shop
        raise Unmeasurable("This DXF couldn't be read.") from exc
    code = doc.header.get("$INSUNITS", 0)
    if code in INSUNITS:
        unit, scale = INSUNITS[code]
        declared = True
    else:
        unit, scale, declared = default_unit, UNIT_MM[default_unit], False
    polylines = list(_paths(doc.modelspace(), scale))
    if not polylines:
        raise Unmeasurable("This DXF has nothing to cut: no lines, arcs or curves.")
    return _measure(polylines, unit, declared)


def _entities(layout, depth: int = 0):
    """What's drawn, with blocks placed (INSERT) opened up, a few levels deep."""
    for entity in layout:
        kind = entity.dxftype()
        if kind == "INSERT" and depth < 4:
            try:
                yield from _entities(entity.virtual_entities(), depth + 1)
            except Exception:  # noqa: BLE001, S112 — a block it can't place is left out
                continue
        elif kind in CUT:
            yield entity


def _paths(layout, scale: float):
    """Each cut entity as (points in mm, length in mm, closed)."""
    from ezdxf import path as dxfpath

    count = 0
    for entity in _entities(layout):
        try:
            p = dxfpath.make_path(entity)
        except Exception:  # noqa: BLE001, S112 — an entity it can't follow is left out
            continue
        for part in p.sub_paths() if p.has_sub_paths else (p,):
            if not len(part):
                continue
            # Fine enough that a small hole's circumference is within a hair.
            points = [
                (v.x * scale, v.y * scale) for v in part.flattening(distance=0.002 * 25.4 / scale)
            ]
            if len(points) < 2:
                continue
            length = sum(math.dist(a, b) for a, b in zip(points, points[1:], strict=False))
            if length <= 0:
                continue
            count += 1
            if count > MAX_PATHS:
                raise Unmeasurable(f"This DXF has more than {MAX_PATHS:,} shapes to measure.")
            closed = math.dist(points[0], points[-1]) < 1e-6 or part.is_closed
            if closed and math.dist(points[0], points[-1]) >= 1e-6:
                points.append(points[0])
                length += math.dist(points[-2], points[-1])
            yield points, length, closed


def _join(open_paths: list, tolerance: float) -> tuple[list, list]:
    """Open paths joined end to end: (closed loops, paths still open)."""
    chains = [list(points) for points in open_paths]
    loops = []
    changed = True
    while changed:
        changed = False
        i = 0
        while i < len(chains):
            chain = chains[i]
            if len(chains[i]) > 2 and math.dist(chain[0], chain[-1]) <= tolerance:
                loops.append(chains.pop(i))
                changed = True
                continue
            for j in range(i + 1, len(chains)):
                other = chains[j]
                if math.dist(chain[-1], other[0]) <= tolerance:
                    chain.extend(other[1:])
                elif math.dist(chain[-1], other[-1]) <= tolerance:
                    chain.extend(other[-2::-1])
                elif math.dist(chain[0], other[-1]) <= tolerance:
                    chain[:0] = other[:-1]
                elif math.dist(chain[0], other[0]) <= tolerance:
                    chain[:0] = other[:0:-1]
                else:
                    continue
                chains.pop(j)
                changed = True
                break
            else:
                i += 1
    return loops, chains


def _area(points) -> float:
    return (
        abs(
            sum(
                a[0] * b[1] - b[0] * a[1]
                for a, b in zip(points, points[1:] + points[:1], strict=False)
            )
        )
        / 2
    )


def _box(points):
    xs, ys = [p[0] for p in points], [p[1] for p in points]
    return min(xs), min(ys), max(xs), max(ys)


def _inside(point, polygon) -> bool:
    x, y = point
    inside = False
    for (x1, y1), (x2, y2) in zip(polygon, polygon[1:] + polygon[:1], strict=False):
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            inside = not inside
    return inside


def _measure(polylines: list, unit: str, declared: bool) -> Measure:
    every = [pt for points, _, _ in polylines for pt in points]
    low_x, low_y, high_x, high_y = _box(every)
    size = [high_x - low_x, high_y - low_y]
    tolerance = max(0.01, max(size) * 1e-6)  # mm
    cut_length = sum(length for _, length, _ in polylines)
    closed = [points for points, _, is_closed in polylines if is_closed]
    joined, still_open = _join([p for p, _, c in polylines if not c], tolerance)
    loops = closed + joined
    boxes = [_box(loop) for loop in loops]
    areas = [_area(loop) for loop in loops]
    outlines = holes = 0
    area = 0.0
    for i, loop in enumerate(loops):
        depth = 0
        bx = boxes[i]
        for j, other in enumerate(loops):
            if i == j or areas[j] <= areas[i]:
                continue
            ox = boxes[j]
            around = ox[0] <= bx[0] and ox[1] <= bx[1] and ox[2] >= bx[2] and ox[3] >= bx[3]
            if around and _inside(loop[0], other):
                depth += 1
        if depth % 2:
            holes += 1
            area -= areas[i]
        else:
            outlines += 1
            area += areas[i]
    return Measure(
        unit=unit,
        declared=declared,
        size=size,
        cut_length=cut_length,
        pierces=len(loops) + len(still_open),
        outlines=outlines,
        holes=holes,
        open_paths=len(still_open),
        area=max(area, 0.0),
    )

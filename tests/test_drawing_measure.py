"""Measuring a flat DXF for cutting (0.12.1): cut length, pierces, outlines and
holes, area and size, in millimeters, in the unit the drawing says it's in."""

import math

import ezdxf
import pytest

from trammel.files import drawing


def _save(doc, tmp_path, name="part.dxf"):
    path = tmp_path / name
    doc.saveas(path)
    return path


def _plate(units=1):
    """A 4 × 3 plate drawn as four separate lines, with two 1/2 in holes and a
    rounded slot drawn as lines and arcs."""
    doc = ezdxf.new()
    if units is not None:
        doc.header["$INSUNITS"] = units
    msp = doc.modelspace()
    corners = [(0, 0), (4, 0), (4, 3), (0, 3)]
    for a, b in zip(corners, corners[1:] + corners[:1], strict=False):
        msp.add_line(a, b)
    msp.add_circle((1, 1), 0.25)
    msp.add_circle((3, 1), 0.25)
    # A 1 × 0.5 slot: two lines and two half circles.
    msp.add_line((1.5, 2), (2.5, 2))
    msp.add_line((1.5, 2.5), (2.5, 2.5))
    msp.add_arc((2.5, 2.25), 0.25, -90, 90)
    msp.add_arc((1.5, 2.25), 0.25, 90, 270)
    msp.add_text("PART 1", dxfattribs={"insert": (0.2, 0.2)})  # not cut
    return doc


def test_a_plate_with_holes_and_a_slot(tmp_path):
    m = drawing.measure(_save(_plate(), tmp_path))
    assert (m.unit, m.declared) == ("in", True)
    assert [round(x / 25.4, 4) for x in m.size] == [4.0, 3.0]
    assert (m.outlines, m.holes, m.pierces, m.open_paths) == (1, 3, 4, 0)
    hole = math.pi * 0.25**2
    slot = 1 * 0.5 + math.pi * 0.25**2
    assert m.area / 645.16 == pytest.approx(12 - 2 * hole - slot, rel=1e-3)
    cut = 14 + 2 * (math.pi * 0.5) + 2 + math.pi * 0.5
    assert m.cut_length / 25.4 == pytest.approx(cut, rel=1e-3)


def test_a_drawing_without_a_unit_is_read_in_the_shops(tmp_path):
    path = _save(_plate(units=0), tmp_path)
    m = drawing.measure(path, default_unit="mm")
    assert (m.unit, m.declared) == ("mm", False)
    assert [round(x, 4) for x in m.size] == [4.0, 3.0]
    assert drawing.measure(path).unit == "in"


def test_two_parts_and_an_open_cut(tmp_path):
    doc = ezdxf.new()
    doc.header["$INSUNITS"] = 4  # mm
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (100, 0), (100, 50), (0, 50)], close=True)
    msp.add_lwpolyline([(150, 0), (200, 0), (200, 50), (150, 50)], close=True)
    msp.add_circle((175, 25), 10)
    msp.add_line((10, 10), (60, 10))  # a score line: open, still a pierce
    m = drawing.measure(_save(doc, tmp_path))
    assert (m.outlines, m.holes, m.open_paths, m.pierces) == (2, 1, 1, 4)
    assert m.area == pytest.approx(5000 + 2500 - math.pi * 100, rel=1e-3)
    assert m.size == pytest.approx([200, 50])


def test_nothing_to_cut(tmp_path):
    doc = ezdxf.new()
    doc.modelspace().add_text("Just a note")
    with pytest.raises(drawing.Unmeasurable):
        drawing.measure(_save(doc, tmp_path))
    bad = tmp_path / "bad.dxf"
    bad.write_bytes(b"not a drawing")
    with pytest.raises(drawing.Unmeasurable):
        drawing.measure(bad)

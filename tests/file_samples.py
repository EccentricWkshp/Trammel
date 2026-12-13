"""Small shop files of each kind, for tests: a DXF drawing, STL and 3MF models,
and LightBurn and G-code files carrying a thumbnail."""

from __future__ import annotations

import base64
import io
import math
import struct
import zipfile

from PIL import Image


def dxf() -> bytes:
    import ezdxf

    doc = ezdxf.new()
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (120, 0), (120, 40), (40, 40), (40, 90), (0, 90)], close=True)
    msp.add_circle((20, 20), 6)
    out = io.StringIO()
    doc.write(out)
    return out.getvalue().encode()


def empty_dxf() -> bytes:
    import ezdxf

    out = io.StringIO()
    ezdxf.new().write(out)
    return out.getvalue().encode()


def _ring(n: int = 24, m: int = 12) -> list:
    def p(a, b):
        u, v = 2 * math.pi * a / n, 2 * math.pi * b / m
        r = 40 + 12 * math.cos(v)
        return (r * math.cos(u), r * math.sin(u), 12 * math.sin(v))

    out = []
    for i in range(n):
        for j in range(m):
            a, b, c, d = p(i, j), p(i + 1, j), p(i + 1, j + 1), p(i, j + 1)
            out += [(a, b, c), (a, c, d)]
    return out


def stl_binary() -> bytes:
    tris = _ring()
    out = bytearray(b"\0" * 80 + struct.pack("<I", len(tris)))
    for tri in tris:
        out += struct.pack("<3f", 0, 0, 0)
        for v in tri:
            out += struct.pack("<3f", *v)
        out += b"\0\0"
    return bytes(out)


def stl_ascii() -> bytes:
    lines = ["solid ring"]
    for tri in _ring(8, 6):
        lines += ["facet normal 0 0 0", "outer loop"]
        lines += [f"vertex {x:.4f} {y:.4f} {z:.4f}" for x, y, z in tri]
        lines += ["endloop", "endfacet"]
    return "\n".join([*lines, "endsolid ring"]).encode()


def _png(color=(200, 80, 40), size=(64, 48)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, color).save(out, "PNG")
    return out.getvalue()


def three_mf(thumbnail: bool = False) -> bytes:
    verts, faces, index = [], [], {}
    for tri in _ring():
        ids = []
        for v in tri:
            key = tuple(round(c, 4) for c in v)
            if key not in index:
                index[key] = len(verts)
                verts.append(key)
            ids.append(index[key])
        faces.append(ids)
    model = (
        '<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" '
        'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"><resources>'
        '<object id="1" type="model"><mesh><vertices>'
        + "".join(f'<vertex x="{x}" y="{y}" z="{z}"/>' for x, y, z in verts)
        + "</vertices><triangles>"
        + "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in faces)
        + '</triangles></mesh></object></resources><build><item objectid="1"/></build></model>'
    )
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr("3D/3dmodel.model", model)
        if thumbnail:
            zf.writestr(
                "_rels/.rels",
                '<?xml version="1.0"?><Relationships>'
                '<Relationship Target="/Metadata/thumbnail.png" '
                'Id="rel1" Type="http://schemas.openxmlformats.org/package/2006/relationships/'
                'metadata/thumbnail"/></Relationships>',
            )
            zf.writestr("Metadata/thumbnail.png", _png((40, 160, 90)))
    return out.getvalue()


def lightburn(thumbnail: bool = True) -> bytes:
    thumb = f'<Thumbnail Source="{base64.b64encode(_png()).decode()}"/>' if thumbnail else ""
    return (
        f'<?xml version="1.0" encoding="UTF-8"?><LightBurnProject AppVersion="1.7.03">{thumb}'
        '<CutSetting type="Cut"><index Value="0"/></CutSetting></LightBurnProject>'
    ).encode()


#: Put before a sample's DOCTYPE: a comment holding something like a tag, and
#: longer than a reader might look at the start of a file, so a guard has to
#: search the whole document to find the DOCTYPE (0.12.5).
HIDES_DOCTYPE = "<!-- <decoy> " + "x" * 5000 + " -->"


def lightburn_pages(thumbnail: bool = True, doctype: bool = False) -> bytes:
    """A LightBurn 2 project with three pages: two tags (an outline and a text's
    saved outline, the second in a page group) and one of other shapes."""
    thumb = f'<Thumbnail Source="{base64.b64encode(_png()).decode()}"/>' if thumbnail else ""
    dtd = HIDES_DOCTYPE + '<!DOCTYPE LightBurnProject [<!ENTITY x "x">]>' if doctype else ""
    tag = (
        '<Shape Type="Rect" CutIndex="10" W="57.15" H="12.7" Cr="0">'
        "<XForm>1 0 0 1 120 120</XForm></Shape>"
        '<Shape Type="Text" CutIndex="0" Str="T" H="12.7"><BackupPath Type="Path" CutIndex="0">'
        "<XForm>1 0 0 1 120 120</XForm>"
        "<VertList>V-2 -4c0x1c1x1V2 -4c0x1c1x1V2 4c0x1c1x1V-2 4c0x1c1x1</VertList>"
        "<PrimList>L0 1L1 2L2 3L3 0</PrimList></BackupPath>"
        "<XForm>1 0 0 1 120 120</XForm></Shape>"
    )
    return (
        f'<?xml version="1.0" encoding="UTF-8"?>{dtd}'
        f'<LightBurnProject AppVersion="2.2.02" Page0Name="Bible - 2.25&quot;">{thumb}'
        f'<CutSetting type="Cut"><index Value="0"/></CutSetting>{tag}'
        '<Shape Type="Group" SubType="Page" Name="Italian &amp; Pizza - 3.75&quot;">'
        f"<XForm>1 0 0 1 0 0</XForm><Children>{tag}</Children></Shape>"
        '<Shape Type="Group" SubType="Page" Name="Shapes"><XForm>1 0 0 1 0 0</XForm><Children>'
        '<Shape Type="Ellipse" CutIndex="2" Rx="10" Ry="5"><XForm>1 0 0 1 50 50</XForm></Shape>'
        '<Shape Type="Bitmap" W="8" H="8"><XForm>1 0 0 1 70 50</XForm></Shape>'
        '<Shape Type="Group"><XForm>1 0 0 1 10 0</XForm><Children>'
        '<Shape Type="Path" CutIndex="3"><XForm>1 0 0 1 40 30</XForm>'
        "<VertList>V0 0V10 0V5 8</VertList><PrimList>LineClosed</PrimList></Shape>"
        "</Children></Shape></Children></Shape>"
        "</LightBurnProject>"
    ).encode()


def gcode(thumbnail: bool = True) -> bytes:
    lines = ["; generated by PrusaSlicer 2.8.1"]
    if thumbnail:
        for size, color in (((16, 12), (0, 0, 255)), ((64, 48), (200, 80, 40))):
            data = base64.b64encode(_png(color, size)).decode()
            lines.append(f"; thumbnail begin {size[0]}x{size[1]} {len(data)}")
            lines += [f"; {data[i : i + 78]}" for i in range(0, len(data), 78)]
            lines.append("; thumbnail end")
    lines += ["G21", "G90", "G28", "G1 X10 Y10 F1200", "M104 S200", "M5"]
    return "\n".join(lines).encode()


# ---------------------------------------------------------------------------
# Boxes, for measuring (0.11.0)
# ---------------------------------------------------------------------------

#: A unit cube's corners and its 12 triangles, wound counterclockwise seen
#: from outside.
CUBE_POINTS = [
    (0, 0, 0),
    (1, 0, 0),
    (1, 1, 0),
    (0, 1, 0),
    (0, 0, 1),
    (1, 0, 1),
    (1, 1, 1),
    (0, 1, 1),
]
CUBE_FACES = [
    (0, 2, 1), (0, 3, 2),  # bottom
    (4, 5, 6), (4, 6, 7),  # top
    (0, 1, 5), (0, 5, 4),  # front
    (2, 3, 7), (2, 7, 6),  # back
    (1, 2, 6), (1, 6, 5),  # right
    (3, 0, 4), (3, 4, 7),  # left
]  # fmt: skip


def box_triangles(size=(10, 20, 30), at=(0, 0, 0), inward=False, open_top=False) -> list:
    faces = CUBE_FACES[:2] + CUBE_FACES[4:] if open_top else CUBE_FACES
    out = []
    for face in faces:
        tri = [tuple(at[k] + CUBE_POINTS[i][k] * size[k] for k in range(3)) for i in face]
        out.append(tuple(reversed(tri)) if inward else tuple(tri))
    return out


def stl_of(triangles) -> bytes:
    out = bytearray(b"\0" * 80 + struct.pack("<I", len(triangles)))
    for tri in triangles:
        out += struct.pack("<3f", 0, 0, 0)
        for v in tri:
            out += struct.pack("<3f", *v)
        out += b"\0\0"
    return bytes(out)


def _mesh_xml(size=(10, 20, 30)) -> str:
    verts = "".join(
        f'<vertex x="{x * size[0]}" y="{y * size[1]}" z="{z * size[2]}"/>'
        for x, y, z in CUBE_POINTS
    )
    tris = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in CUBE_FACES)
    return f"<mesh><vertices>{verts}</vertices><triangles>{tris}</triangles></mesh>"


CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
PRODUCTION = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"


def three_mf_boxes(unit: str = "millimeter", doctype: bool = False) -> bytes:
    """Two 10 × 20 × 30 boxes, the second placed 50 along X by its build item,
    the first turned a quarter turn about Z (so 20 × 10 × 30) by a component."""
    model = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        + (HIDES_DOCTYPE + '<!DOCTYPE model [<!ENTITY x "x">]>' if doctype else "")
        + f'<model unit="{unit}" xmlns="{CORE}"><resources>'
        f'<object id="1" type="model">{_mesh_xml()}</object>'
        '<object id="2" type="model"><components>'
        # A quarter turn about Z: x' = -y, y' = x; then moved back to positive.
        '<component objectid="1" transform="0 1 0 -1 0 0 0 0 1 20 0 0"/>'
        "</components></object>"
        "</resources><build>"
        '<item objectid="2"/>'
        '<item objectid="1" transform="1 0 0 0 1 0 0 0 1 50 0 0"/>'
        "</build></model>"
    )
    return _package({"3D/3dmodel.model": model})


def three_mf_production() -> bytes:
    """A box kept in a part of its own (the production extension, as Bambu
    Studio and PrusaSlicer write), placed by the main model 5 up along Z."""
    part = (
        f'<?xml version="1.0"?><model unit="millimeter" xmlns="{CORE}"><resources>'
        f'<object id="7" type="model">{_mesh_xml((10, 10, 10))}</object>'
        "</resources><build/></model>"
    )
    root = (
        f'<?xml version="1.0"?><model unit="millimeter" xmlns="{CORE}" xmlns:p="{PRODUCTION}">'
        '<resources><object id="1" type="model"><components>'
        '<component p:path="/3D/Objects/box.model" objectid="7"/>'
        "</components></object></resources>"
        '<build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 0 0 5"/></build></model>'
    )
    return _package({"3D/3dmodel.model": root, "3D/Objects/box.model": part})


def step(size=(10, 20, 30), unit: str = "MM", hole: float = 0, tmp_path=None) -> bytes:
    """A box as a STEP file, written by OpenCascade in `unit` ("MM" or "INCH"),
    with a hole of that diameter (mm) straight through it from top to bottom
    when `hole` is given. Needs OCP (tests skip without it)."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    from trammel.files.samples import step_bytes

    shape = BRepPrimAPI_MakeBox(*size).Shape()
    if hole:
        axis = gp_Ax2(gp_Pnt(size[0] / 2, size[1] / 2, -1), gp_Dir(0, 0, 1))
        cylinder = BRepPrimAPI_MakeCylinder(axis, hole / 2, size[2] + 2).Shape()
        shape = BRepAlgoAPI_Cut(shape, cylinder).Shape()
    return step_bytes(shape, unit)


# Sheet metal parts and a block as STEP: built in trammel/files/samples.py, which
# the demo data uses too.
from trammel.files.samples import block, bracket, channel  # noqa: E402, F401


def _package(parts: dict) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as zf:
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0"?><Relationships>'
            '<Relationship Target="/3D/3dmodel.model" Id="rel0" '
            'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>'
            "</Relationships>",
        )
        for name, text in parts.items():
            zf.writestr(name, text)
    return out.getvalue()

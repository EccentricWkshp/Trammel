"""LightBurn projects drawn page by page (FR-DOC-4, 0.12.5).

LightBurn 2 keeps several pages in one project: the shapes outside any page
are the first page (named by the project's Page0Name), and each group of
SubType "Page" is another, in order. The thumbnail LightBurn saves shows only
the page that was open, so a project with more than one page is drawn here
instead: every page outlined in its layer's color, in a grid at true relative
size, each under its name. Text is drawn from the outline LightBurn keeps with
it (its BackupPath); a picture is drawn as a gray box the size it's placed at.

The geometry, as LightBurn writes it:

* XForm "a b c d e f": x' = a·x + c·y + e, y' = b·x + d·y + f, millimeters,
  with y up. A group's transform applies to its children; a text's outline
  carries its own transform, in the text's parent's space.
* Rect W, H (and corner radius Cr) and Ellipse Rx, Ry, centered on the origin.
* Path: VertList, each vertex "V x y" with optional control points
  "c0x…c0y…" (leaving it) and "c1x…c1y…" (arriving at it); "c0x1" alone means
  none. PrimList: "L a b" a line from vertex a to b, "B a b" a curve from a to
  b through a's c0 and b's c1; or "Line" / "LineClosed" for straight lines
  through every vertex in turn. Older files list <V> and <P> elements instead.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from html import escape
from pathlib import Path

#: Segments drawn in all, past which the file keeps its saved thumbnail.
MAX_SEGMENTS = 400_000
#: The drawing's size on the page, at most, in millimeters (as DXF previews).
MAX_MM = 400

#: LightBurn's layer colors, by cut index.
COLORS = (
    "#000000", "#0000ff", "#ff0000", "#00e000", "#d0d000", "#ff8000", "#00e0e0", "#ff00ff",
    "#b4b4b4", "#0000a0", "#a00000", "#00a000", "#a0a000", "#c08000", "#00a0ff", "#a000a0",
    "#808080", "#7d87b9", "#bb7784", "#4a6fe3", "#d33f6a", "#8cd78c", "#f0b98d", "#f6c4e1",
    "#fa9ed4", "#500a78", "#b45a00", "#004754", "#86fa88", "#ffdb66",
)  # fmt: skip
#: A circle's quarter as a Bézier curve: the control points' distance.
KAPPA = 0.5522847498

_NUMBER = r"-?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?"
_VERTEX = re.compile(rf"V({_NUMBER})\s+({_NUMBER})((?:c[01][xy]{_NUMBER})*)")
_CONTROL = re.compile(rf"c([01])([xy])({_NUMBER})")
_PRIM = re.compile(r"([LB])(\d+)\s+(\d+)")


class TooBig(Exception):
    """More to draw than a preview should."""


@dataclass
class Page:
    name: str
    #: (layer color, SVG path data) for each shape.
    paths: list[tuple[str, str]] = field(default_factory=list)
    #: Gray boxes where pictures are placed, as path data.
    boxes: list[str] = field(default_factory=list)
    low: list[float] = field(default_factory=lambda: [math.inf, math.inf])
    high: list[float] = field(default_factory=lambda: [-math.inf, -math.inf])

    @property
    def empty(self) -> bool:
        return self.low[0] > self.high[0]


def _xform(el) -> tuple[float, ...]:
    text = el.findtext("XForm")
    if text:
        values = [float(v) for v in text.split()]
        if len(values) == 6 and all(math.isfinite(v) for v in values):
            return tuple(values)
    return (1, 0, 0, 1, 0, 0)


def _compose(outer, inner) -> tuple[float, ...]:
    a, b, c, d, e, f = outer
    a2, b2, c2, d2, e2, f2 = inner
    return (
        a * a2 + c * b2,
        b * a2 + d * b2,
        a * c2 + c * d2,
        b * c2 + d * d2,
        a * e2 + c * f2 + e,
        b * e2 + d * f2 + f,
    )


def _number(el, name: str) -> float:
    try:
        value = float(el.get(name, 0))
    except ValueError:
        return 0.0
    return value if math.isfinite(value) else 0.0


class _Drawing:
    """Shapes turned into SVG path data, y flipped so the page reads upright."""

    def __init__(self):
        self.segments = 0

    def _count(self, n: int) -> None:
        self.segments += n
        if self.segments > MAX_SEGMENTS:
            raise TooBig

    def _point(self, page: Page, m, x: float, y: float) -> str:
        a, b, c, d, e, f = m
        px, py = a * x + c * y + e, -(b * x + d * y + f)
        page.low[0], page.low[1] = min(page.low[0], px), min(page.low[1], py)
        page.high[0], page.high[1] = max(page.high[0], px), max(page.high[1], py)
        return f"{px:.3f} {py:.3f}"

    def path(self, page: Page, m, vertices, prims, closed_lines=None) -> str:
        """Path data from vertices [(x, y, c0, c1)] and primitives [(kind, a, b)]."""
        if closed_lines is not None:
            n = len(vertices)
            prims = [("L", i, i + 1) for i in range(n - 1)]
            if closed_lines and n > 2:
                prims.append(("L", n - 1, 0))
        self._count(len(prims))
        out, at = [], None
        for kind, i, j in prims:
            if not (0 <= i < len(vertices) and 0 <= j < len(vertices)):
                continue
            x0, y0, c0, _ = vertices[i]
            x1, y1, _, c1 = vertices[j]
            if at != i:
                out.append("M" + self._point(page, m, x0, y0))
            if kind == "B":
                p0 = c0 or (x0, y0)
                p1 = c1 or (x1, y1)
                out.append("C" + " ".join(self._point(page, m, *p) for p in (p0, p1, (x1, y1))))
            else:
                out.append("L" + self._point(page, m, x1, y1))
            at = j
        return "".join(out)

    def shape(self, page: Page, el, outer) -> None:
        kind = el.get("Type")
        if kind == "Group":
            m = _compose(outer, _xform(el))
            for child in el.findall("./Children/Shape"):
                self.shape(page, child, m)
            return
        if kind == "Text":
            backup = el.find("BackupPath")
            if backup is not None:
                self.shape(page, backup, outer)
            return
        m = _compose(outer, _xform(el))
        color = COLORS[int(_number(el, "CutIndex")) % len(COLORS)]
        if kind == "Path":
            data = self._path_shape(page, el, m)
        elif kind == "Rect":
            data = self._rect(page, m, _number(el, "W"), _number(el, "H"), _number(el, "Cr"))
        elif kind == "Ellipse":
            data = self._ellipse(page, m, _number(el, "Rx"), _number(el, "Ry"))
        elif kind == "Bitmap":
            page.boxes.append(self._rect(page, m, _number(el, "W"), _number(el, "H"), 0))
            return
        else:
            return
        if data:
            page.paths.append((color, data))

    def _path_shape(self, page: Page, el, m) -> str:
        vert_text = el.findtext("VertList")
        if vert_text is not None:
            vertices = []
            for match in _VERTEX.finditer(vert_text):
                controls = {}
                for which, axis, value in _CONTROL.findall(match.group(3)):
                    controls[which + axis] = float(value)
                c0 = (controls["0x"], controls["0y"]) if {"0x", "0y"} <= controls.keys() else None
                c1 = (controls["1x"], controls["1y"]) if {"1x", "1y"} <= controls.keys() else None
                vertices.append((float(match.group(1)), float(match.group(2)), c0, c1))
                self._count(1)
            prim_text = (el.findtext("PrimList") or "").strip()
            if prim_text in ("Line", "LineClosed"):
                return self.path(page, m, vertices, [], closed_lines=prim_text == "LineClosed")
            prims = [(k, int(a), int(b)) for k, a, b in _PRIM.findall(prim_text)]
            return self.path(page, m, vertices, prims)
        # Older files: <V vx= vy= c0x= …/> and <P T="L|B" p0= p1=/>.
        vertices = []
        for v in el.findall("V"):
            c0 = (_number(v, "c0x"), _number(v, "c0y")) if v.get("c0x") is not None else None
            c1 = (_number(v, "c1x"), _number(v, "c1y")) if v.get("c1x") is not None else None
            vertices.append((_number(v, "vx"), _number(v, "vy"), c0, c1))
            self._count(1)
        prims = [
            ("B" if p.get("T") == "B" else "L", int(_number(p, "p0")), int(_number(p, "p1")))
            for p in el.findall("P")
        ]
        return self.path(page, m, vertices, prims)

    def _rect(self, page: Page, m, w: float, h: float, r: float) -> str:
        if w <= 0 or h <= 0:
            return ""
        x, y = w / 2, h / 2
        r = max(0.0, min(r, x, y))
        if not r:
            corners = [(-x, -y, None, None), (x, -y, None, None), (x, y, None, None)]
            corners.append((-x, y, None, None))
            return self.path(page, m, corners, [], closed_lines=True) + "Z"
        k = r * KAPPA
        # Around from the bottom edge's left end, each corner a quarter curve.
        v = [
            (-x + r, -y, None, (-x + r - k, -y)),
            (x - r, -y, (x - r + k, -y), None),
            (x, -y + r, None, (x, -y + r - k)),
            (x, y - r, (x, y - r + k), None),
            (x - r, y, None, (x - r + k, y)),
            (-x + r, y, (-x + r - k, y), None),
            (-x, y - r, None, (-x, y - r + k)),
            (-x, -y + r, (-x, -y + r - k), None),
        ]
        prims = [
            ("L", 0, 1), ("B", 1, 2), ("L", 2, 3), ("B", 3, 4),
            ("L", 4, 5), ("B", 5, 6), ("L", 6, 7), ("B", 7, 0),
        ]  # fmt: skip
        return self.path(page, m, v, prims) + "Z"

    def _ellipse(self, page: Page, m, rx: float, ry: float) -> str:
        if rx <= 0 or ry <= 0:
            return ""
        kx, ky = rx * KAPPA, ry * KAPPA
        v = [
            (rx, 0, (rx, ky), (rx, -ky)),
            (0, ry, (-kx, ry), (kx, ry)),
            (-rx, 0, (-rx, -ky), (-rx, ky)),
            (0, -ry, (kx, -ry), (-kx, -ry)),
        ]
        prims = [("B", 0, 1), ("B", 1, 2), ("B", 2, 3), ("B", 3, 0)]
        return self.path(page, m, v, prims) + "Z"


def read_pages(root) -> list[Page]:
    """The project's pages, in order: the shapes outside any page first."""
    drawing = _Drawing()
    identity = (1, 0, 0, 1, 0, 0)
    first = Page(root.get("Page0Name") or "Page 1")
    pages = [first]
    for el in root.findall("Shape"):
        if el.get("Type") == "Group" and el.get("SubType") == "Page":
            page = Page(el.get("Name") or f"Page {len(pages) + 1}")
            pages.append(page)
            m = _xform(el)
            for child in el.findall("./Children/Shape"):
                drawing.shape(page, child, m)
        else:
            drawing.shape(first, el, identity)
    # A project whose every shape sits on pages has nothing on the first.
    if len(pages) > 1 and first.empty and not root.get("Page0Name"):
        pages.remove(first)
    return pages


def _root(path: Path, max_bytes: int):
    import xml.etree.ElementTree as ET

    from . import xmlguard

    if path.stat().st_size > max_bytes:
        return None
    with path.open("rb") as fh:
        if xmlguard.refused(fh):
            return None
    return ET.parse(path).getroot()  # noqa: S314 — no DTD (xmlguard)


def svg(path: Path, max_bytes: int, *, single: bool = False) -> bytes | None:
    """Every page drawn in a grid, as SVG; None for a project with one page
    (unless `single`), with nothing to draw, or too big to draw."""
    root = _root(path, max_bytes)
    if root is None:
        return None
    try:
        pages = read_pages(root)
    except TooBig:
        return None
    if (len(pages) < 2 and not single) or all(p.empty for p in pages):
        return None
    return _layout(pages)


def _layout(pages: list[Page]) -> bytes:
    drawn = [p for p in pages if not p.empty]
    cell_w = max(p.high[0] - p.low[0] for p in drawn) or 1.0
    cell_h = max(p.high[1] - p.low[1] for p in drawn) or 1.0
    font = max(cell_w, cell_h) * 0.045
    gap = font * 1.2
    caption = font * 1.6
    step_w, step_h = cell_w + gap, cell_h + caption + gap
    # Columns that make the whole nearest four by three.
    n = len(pages)
    columns = min(
        range(1, n + 1),
        key=lambda c: abs(math.log((c * step_w) / (math.ceil(n / c) * step_h) / (4 / 3))),
    )
    rows = math.ceil(n / columns)
    width, height = columns * step_w + gap, rows * step_h + gap
    scale = min(1.0, MAX_MM / max(width, height))
    out = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<svg xmlns="http://www.w3.org/2000/svg" '
        f'width="{width * scale:.1f}mm" height="{height * scale:.1f}mm" '
        f'viewBox="0 0 {width:.3f} {height:.3f}">',
        f'<rect width="{width:.3f}" height="{height:.3f}" fill="#fff"/>',
        f'<g font-family="sans-serif" font-size="{font:.3f}" fill="#444">',
    ]
    for i, page in enumerate(pages):
        x = gap + (i % columns) * step_w
        y = gap + (i // columns) * step_h
        out.append(f'<text x="{x:.3f}" y="{y + font:.3f}">{escape(f"{i + 1}. {page.name}")}</text>')
    out.append("</g>")
    for i, page in enumerate(pages):
        if page.empty:
            continue
        w, h = page.high[0] - page.low[0], page.high[1] - page.low[1]
        x = gap + (i % columns) * step_w + (cell_w - w) / 2 - page.low[0]
        y = gap + (i // columns) * step_h + caption + (cell_h - h) / 2 - page.low[1]
        out.append(f'<g transform="translate({x:.3f} {y:.3f})">')
        for box in page.boxes:
            out.append(
                f'<path d="{box}" fill="#ddd" stroke="#999" vector-effect="non-scaling-stroke"/>'
            )
        for color, data in page.paths:
            out.append(
                f'<path d="{data}" fill="none" stroke="{color}" stroke-width="1" '
                'vector-effect="non-scaling-stroke"/>'
            )
        out.append("</g>")
    out.append("</svg>")
    return "\n".join(out).encode()

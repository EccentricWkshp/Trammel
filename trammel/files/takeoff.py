"""What an estimate can take from a file (0.12.1): its takeoff.

A sheet metal part's flat pattern (a STEP file) gives the blank, the cut and the
bends, laid out for its material's K-factor; a flat DXF drawing gives the cut and
the blank; a 3D model gives its surface area and volume; a sliced print (0.12.2:
G-code, or a sliced 3MF) gives its print time, filament and pieces. Estimators
fill their forms from it, and every number stays editable. Lengths are in
millimeters.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from .models import Document


@dataclass
class Takeoff:
    document: Document
    #: Where the numbers came from: "flat pattern", "DXF drawing", "3D model".
    source: str
    #: The unit the file is in ("in" or "mm"): the estimate shows it so.
    unit: str
    #: The blank: its rectangle, and its own area (less its holes).
    blank: list | None = None
    area: float | None = None
    cut_length: float | None = None
    pierces: int | None = None
    outlines: int | None = None
    thickness: float | None = None
    #: Each bend's angle (degrees) and length along its fold.
    bends: list = field(default_factory=list)
    #: A 3D model's: every face's area, and its volume (mm³).
    surface: float | None = None
    volume: float | None = None
    #: The shop's material it's laid out for (a flat pattern's).
    material: object = None
    #: A sliced print's (0.12.2): its time, filament, pieces and filament type.
    print_seconds: int | None = None
    filament_g: float | None = None
    pieces: int | None = None
    filament: str = ""
    notes: list = field(default_factory=list)

    @property
    def measured(self) -> bool:
        """Whether it gave anything to fill a form with."""
        return bool(
            self.blank or self.surface or self.volume or self.print_seconds or self.filament_g
        )

    @property
    def label(self) -> str:
        return f"{self.document.title} ({self.source})"

    def summary(self) -> str:
        """What it measured, in its unit: "a 12 × 8 in blank, 41.2 in of cut, 6
        pierces, 2 bends"."""

        def length(mm: float) -> str:
            value = mm / 25.4 if self.unit == "in" else mm
            return f"{value:,.3f}".rstrip("0").rstrip(".") + f" {self.unit}"

        def area(mm2: float) -> str:
            if self.unit == "in":
                return f"{mm2 / 645.16:,.2f} in²"
            return f"{mm2:,.0f} mm²"

        parts = []
        if self.blank:
            w, h = self.blank
            parts.append(f"a {length(max(w, h)).split()[0]} × {length(min(w, h))} blank")
        if self.area:
            parts.append(f"{area(self.area)} of material")
        if self.cut_length:
            parts.append(f"{length(self.cut_length)} of cut")
        if self.pierces:
            parts.append(f"{self.pierces} pierce{'s' if self.pierces != 1 else ''}")
        if self.bends:
            parts.append(f"{len(self.bends)} bend{'s' if len(self.bends) != 1 else ''}")
        if self.thickness:
            parts.append(f"{length(self.thickness)} thick")
        if self.surface:
            parts.append(f"{area(self.surface)} of surface")
        if self.print_seconds:
            hours, minutes = divmod(round(self.print_seconds / 60), 60)
            parts.append(
                f"{hours} h {minutes} min of printing" if hours else f"{minutes} min of printing"
            )
        if self.filament_g:
            parts.append(f"{self.filament_g:,.1f} g of {self.filament or 'filament'}")
        if self.pieces:
            parts.append(f"{self.pieces} piece{'s' if self.pieces != 1 else ''}")
        if self.volume and not self.print_seconds:
            parts.append(f"{self.volume / 1000:,.2f} cm³ of model")
        return ", ".join(parts)


#: What a file can give: a flat pattern, a DXF drawing, a 3D model, a sliced print.
SOURCES = frozenset({"flat", "dxf", "model", "sliced"})


def sources(blob) -> set[str]:
    """What `blob` could give, without opening it. A 3MF may be sliced too:
    that's found when it's chosen."""
    out = set()
    if blob.flat:
        out.add("flat")
    if blob.kind == "dxf":
        out.add("dxf")
    if blob.model:
        out.add("model")
    if blob.kind == "gcode":
        out.add("sliced")
    return out


def candidates(*targets, reads=SOURCES):
    """Documents attached to `targets` that could give a takeoff an estimator
    `reads` (some of SOURCES). Cheap: nothing is measured until one is chosen."""
    from . import services

    seen, out = set(), []
    for target in targets:
        if target is None:
            continue
        for link in services.attachments_for(target):
            doc = link.document
            blob = doc.current.blob if doc.current else None
            if blob is None or doc.pk in seen:
                continue
            if sources(blob) & set(reads):
                seen.add(doc.pk)
                out.append(doc)
    return out


def take(document: Document, default_unit: str = "in") -> Takeoff | None:
    """The takeoff of `document`'s current revision, or None if it has none.
    A DXF is measured the first time, and kept."""
    from . import services

    if document.current is None:
        return None
    blob = document.current.blob
    model = blob.model or {}
    unit = _unit(model.get("unit"), default_unit)
    if blob.flat:
        made = services.flat_pattern(document)
        if made is not None:
            pattern, choice = made
            t = Takeoff(
                document,
                "flat pattern",
                unit,
                blank=list(pattern.size),
                area=pattern.area,
                cut_length=pattern.cut_length,
                pierces=pattern.pierces,
                outlines=1,
                thickness=pattern.thickness,
                bends=[{"angle": b.angle, "length": b.length} for b in pattern.bends],
                surface=model.get("area"),
                volume=model.get("volume"),
                material=choice.material,
            )
            return t
    if blob.kind == "dxf":
        measured = drawing_of(blob, default_unit)
        if "error" in measured:
            return Takeoff(document, "DXF drawing", default_unit, notes=[measured["error"]])
        t = Takeoff(
            document,
            "DXF drawing",
            measured["unit"] if measured["unit"] in ("in", "mm") else default_unit,
            blank=measured["size"],
            area=measured["area"],
            cut_length=measured["cut_length"],
            pierces=measured["pierces"],
            outlines=measured["outlines"],
        )
        if not measured["declared"]:
            t.notes.append(
                f"The drawing doesn't say its unit, so it was read in {measured['unit']}."
            )
        if measured["outlines"] > 1:
            t.notes.append(
                f"It holds {measured['outlines']} separate parts; the numbers are for all of "
                "them together."
            )
        if measured["open_paths"]:
            n = measured["open_paths"]
            t.notes.append(
                f"{n} open line{'s' if n != 1 else ''} (not closed into a shape) "
                f"{'are' if n != 1 else 'is'} counted as cuts."
            )
        return t
    if blob.kind in ("gcode", "3mf"):
        from . import sliced

        found = sliced.read(services.blob_path(blob), blob.kind)
        if found is not None:
            kind = "sliced 3MF" if blob.kind == "3mf" else "G-code"
            return Takeoff(
                document,
                f"{found.slicer} {kind}" if found.slicer else kind,
                unit,
                surface=model.get("area"),
                volume=model.get("volume"),
                print_seconds=found.seconds,
                filament_g=found.grams,
                pieces=found.pieces,
                filament=found.filament,
                notes=found.notes,
            )
        if blob.kind == "gcode":
            return Takeoff(
                document,
                "G-code",
                unit,
                notes=["It has no slicer's print time or filament in it."],
            )
    if model:
        t = Takeoff(
            document, "3D model", unit, surface=model.get("area"), volume=model.get("volume")
        )
        if model.get("volume") and not model.get("solid"):
            t.notes.append("The model isn't closed, so its volume is approximate.")
        return t
    return None


def drawing_of(blob, default_unit: str) -> dict:
    """A DXF's measurement, made once and kept on the blob. The unit a drawing
    without one is read in is the shop's, so it's measured again if that's
    what's asked and it was read otherwise."""
    from . import drawing, services

    kept = blob.drawing
    if kept and (kept.get("error") or kept.get("declared") or kept.get("unit") == default_unit):
        return kept
    try:
        measured = drawing.measure(services.blob_path(blob), default_unit).as_dict()
    except drawing.Unmeasurable as exc:
        measured = {"error": str(exc)}
    blob.drawing = measured
    blob.save(update_fields=["drawing"])
    return measured


def _unit(model_unit: str | None, default_unit: str) -> str:
    if model_unit in ("inch", "foot"):
        return "in"
    if model_unit in ("millimeter", "centimeter", "meter", "micron"):
        return "mm"
    return default_unit

"""
Built-in quote estimators (FR-QUO-2, SPEC §4.5).

Every estimator takes structured inputs and returns one priced quote line with a
visible cost breakdown. Rates come from the quote revision, which copied them
from Shop rates and machines and may override them (FR-QUO-3).

Pricing rules, the same for every estimator:

* Materials: quantity × the material's cost per unit, plus the consumables
  allowance, then the material markup (the material's own, else the quote's).
* Labor: hours × the labor rate.
* Machine time: hours × the machine's hourly rate, costed at its calculated cost
  rate (the machine rate calculator).
* Overhead: (labor + machine hours) × the overhead rate.
* Per-piece inputs are multiplied by the quantity; setup time is counted once.

Adding an estimator means a subclass here and an entry in `ESTIMATORS`.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from decimal import Decimal

from django import forms

from trammel.core import units
from trammel.core.money import format_rate, plain_decimal, round_money
from trammel.shop.forms import MaterialChoiceField
from trammel.shop.models import Machine, Material

D = Decimal
ZERO = D("0")
HOUR = D("60")


@dataclass
class Rates:
    labor: Decimal
    overhead: Decimal
    markup: Decimal  # percent
    consumables: Decimal  # percent

    @classmethod
    def of(cls, revision) -> Rates:
        return cls(
            revision.labor_rate,
            revision.overhead_rate,
            revision.material_markup,
            revision.consumables_pct,
        )


@dataclass
class Result:
    description: str
    quantity: Decimal
    line_total: Decimal = ZERO
    cost_total: Decimal = ZERO
    breakdown: list[dict] = field(default_factory=list)
    split: dict = field(default_factory=dict)

    @property
    def unit_price(self) -> Decimal:
        return (self.line_total / self.quantity).quantize(D("0.0001")) if self.quantity else ZERO

    @property
    def unit_cost(self) -> Decimal:
        return (self.cost_total / self.quantity).quantize(D("0.0001")) if self.quantity else ZERO


class _Builder:
    """Accumulates priced components into a Result."""

    def __init__(self, description: str, quantity: Decimal, rates: Rates):
        self.result = Result(description, quantity)
        self.rates = rates
        self.hours = ZERO

    def _add(self, category: str, label: str, detail: str, cost: Decimal, price: Decimal, **extra):
        cost, price = round_money(cost), round_money(price)
        r = self.result
        r.breakdown.append(
            {
                "label": label,
                "detail": detail,
                "cost": str(cost),
                "price": str(price),
                "category": category,
                **extra,
            }
        )
        r.cost_total += cost
        r.line_total += price
        r.split[category] = str(D(r.split.get(category, "0")) + price)

    def material(
        self, material: Material, qty: Decimal, unit: str, label: str = "Material", note: str = ""
    ):
        if not material or not qty:
            return
        base = qty * material.cost_per(unit)
        cost = base * (1 + self.rates.consumables / 100)
        markup = material.markup if material.markup is not None else self.rates.markup
        price = cost * (1 + markup / 100)
        detail = f"{_n(qty)} {units.get(unit).label} of {material}"
        if note:
            detail += f" ({note})"
        if self.rates.consumables:
            detail += f" + {self.rates.consumables.normalize():f}% consumables"
        detail += f", {markup.normalize():f}% markup"
        # Which material and how much, so a work order plans the real quantity.
        self._add(
            "materials",
            label,
            detail,
            cost,
            price,
            material=str(material.pk),
            quantity=str(plain_decimal(qty)),
            unit=unit,
        )

    def labor(self, hours: Decimal, label: str = "Labor"):
        if not hours:
            return
        amount = hours * self.rates.labor
        self.hours += hours
        self._add(
            "labor",
            label,
            f"{_n(hours)} h × {format_rate(self.rates.labor)}",
            amount,
            amount,
            hours=str(plain_decimal(hours)),
        )

    def machine(self, machine: Machine, hours: Decimal, label: str = "Machine time"):
        if not machine or not hours:
            return
        amount = hours * machine.hourly_rate
        self.hours += hours
        self._add(
            "machine",
            f"{label} — {machine}",
            f"{_n(hours)} h × {format_rate(machine.hourly_rate)}",
            hours * machine.cost_rate,
            amount,
            # How long and on which machine, so the quote shows production time.
            hours=str(plain_decimal(hours)),
            machine=str(machine.pk),
        )

    def other(self, label: str, amount: Decimal, detail: str = ""):
        if amount:
            self._add("other", label, detail, amount, amount)

    def finish(self) -> Result:
        if self.rates.overhead and self.hours:
            amount = self.hours * self.rates.overhead
            self._add(
                "other",
                "Shop overhead",
                f"{_n(self.hours)} h × {format_rate(self.rates.overhead)}",
                amount,
                amount,
            )
        return self.result


def _materials(*categories):
    qs = Material.objects.filter(is_active=True)
    return qs.filter(category__in=categories) if categories else qs


def _machines(*kinds):
    qs = Machine.objects.filter(is_active=True)
    return qs.filter(kind__in=kinds) if kinds else qs


def keep_choices(form: forms.Form, values: dict | None) -> forms.Form:
    """A line being edited keeps what it was made with (0.12.4): each menu also
    offers the line's own choice, so a material or machine archived since, or a
    material of a kind its estimator no longer lists, stays on the line and
    can be chosen again. A cut list's rows keep theirs the same way."""
    if not values:
        return form

    def widen(menu, pks):
        pks = {str(pk) for pk in pks if pk}
        if pks and isinstance(menu, forms.ModelChoiceField):
            model = menu.queryset.model
            # Deleted since (still in the trash) too: the line is the record.
            kept = getattr(model, "all_objects", model._default_manager).filter(pk__in=pks)
            menu.queryset = menu.queryset | kept

    for name, menu in form.fields.items():
        widen(menu, [values.get(name)])
    for name, rows in vars(form).items():
        if isinstance(rows, forms.BaseFormSet) and isinstance(values.get(name), list):
            given = [v for v in values[name] if isinstance(v, dict)]
            for row in rows.forms:
                for row_name, menu in row.fields.items():
                    widen(menu, [v.get(row_name) for v in given])
    return form


def _dec(**kw):
    kw.setdefault("required", False)
    kw.setdefault("min_value", 0)
    kw.setdefault("initial", 0)
    return forms.DecimalField(max_digits=12, decimal_places=4, **kw)


def _n(value: Decimal) -> str:
    """A quantity as it reads: 12.5, not 12.5000; 0.3333 at most."""
    value = Decimal(value)
    if value != value.to_integral_value():
        value = value.quantize(D("0.0001"))
    return f"{value.normalize():f}"


class Sectioned:
    """A long form shown in headed sections (partials/form_body.html): fields
    not named in `sections` come first, under no heading. A section named by a
    string rather than fields is a set of rows (a formset, 0.12.3), shown as a
    table with a button to add one."""

    sections: tuple = ()

    def groups(self):
        named = {n for _, names in self.sections if not isinstance(names, str) for n in names}
        first = [f for f in self.visible_fields() if f.name not in named]
        out = [("", first, None)] if first else []
        for title, names in self.sections:
            if isinstance(names, str):
                out.append((title, [], getattr(self, names)))
                continue
            fields = [self[name] for name in names if name in self.fields]
            if fields:
                out.append((title, fields, None))
        return out


def _from_mm(mm: float, unit: str, places: int | None = None) -> Decimal:
    """A length the file gave (mm) in the estimate's unit, rounded as it's read."""
    value = D(str(mm)) / units.get(unit).factor.numerator * units.get(unit).factor.denominator
    if places is None:
        places = 1 if unit == "mm" else 3
    return value.quantize(D(1).scaleb(-places))


def _area_from_mm2(mm2: float, unit: str) -> Decimal:
    """An area the file gave (mm²) in the square of the estimate's length unit."""
    square = units.get(SQUARE[unit])
    value = D(str(mm2)) / square.factor.numerator * square.factor.denominator
    return value.quantize(D("0.01") if unit == "mm" else D("0.001"))


def _sheet_material(takeoff, choices):
    """The file's material when it's one the estimate offers."""
    material = getattr(takeoff, "material", None)
    if material is not None and choices.filter(pk=material.pk).exists():
        return material.pk
    return None


def _cutting(b, *, machine, cut, pierces, unit, data):
    """Price `cut` (total length, in `unit`) and `pierces` on `machine`: by its
    time at the feed rate, or per unit of length and per pierce."""
    feed = data.get("feed_rate") or ZERO
    minutes = (cut / feed if feed else ZERO) + pierces * (data.get("pierce_seconds") or ZERO) / 60
    hours = minutes / HOUR
    if data.get("pricing") == "length":
        per_len = data.get("price_per_length") or ZERO
        per_pierce = data.get("price_per_pierce") or ZERO
        price = cut * per_len + pierces * per_pierce
        detail = f"{_n(cut)} {unit} × {_n(per_len)}"
        if pierces:
            detail += f" + {_n(pierces)} pierces × {_n(per_pierce)}"
        b.hours += hours
        b._add("machine", f"Cutting — {machine}", detail, hours * machine.cost_rate, price)
    else:
        b.machine(machine, hours, label="Cutting")


class Estimator:
    key = ""
    name = ""
    description = ""

    #: The material categories its material menu lists unless Quote settings
    #: say otherwise (0.12.4). Empty: not the shop's choice (the generic
    #: estimator lists everything, 3D printing filament).
    material_categories: tuple[str, ...] = ()

    def categories(self) -> list[str]:
        """The categories its material menu lists: the shop's choice, else its own."""
        from .models import QuoteSettings

        chosen = (QuoteSettings.load().estimator_materials or {}).get(self.key)
        return list(chosen or self.material_categories)

    def materials(self):
        return _materials(*self.categories())

    def form_class(self) -> type[forms.Form]:
        raise NotImplementedError

    def estimate(self, data: dict, rates: Rates) -> Result:
        raise NotImplementedError

    #: What it can take from a file (files/takeoff.py SOURCES): offered only those.
    reads = frozenset({"flat", "dxf", "model"})

    def from_file(self, takeoff) -> dict:
        """Form values from a file's takeoff (files/takeoff.py, 0.12.1), or {}
        when this estimator takes nothing from files."""
        return {}

    @property
    def takes_files(self) -> bool:
        return type(self).from_file is not Estimator.from_file

    @staticmethod
    def clean_inputs(data: dict) -> dict:
        """Cleaned form data → JSON-safe inputs, stored on the line. Rows (a
        cut list) are a list of such dicts."""
        out = {}
        for key, value in data.items():
            if hasattr(value, "pk"):
                out[key] = str(value.pk)
            elif isinstance(value, Decimal):
                out[key] = str(value)
            elif isinstance(value, list) and all(isinstance(v, dict) for v in value):
                out[key] = [Estimator.clean_inputs(v) for v in value]
            else:
                out[key] = value
        return out


class GenericEstimator(Estimator):
    key = "generic"
    name = "Generic (materials + labor + machine time)"
    description = "For anything without an estimator of its own."

    def form_class(self):
        class GenericForm(forms.Form):
            description = forms.CharField(max_length=300)
            quantity = _dec(label="Quantity (pieces)", min_value=1, initial=1, required=True)
            material = MaterialChoiceField(_materials(), required=False)
            material_quantity = _dec(label="Material per piece")
            material_unit = forms.ChoiceField(
                choices=[("", "— material's own unit —"), *units.UNIT_CHOICES], required=False
            )
            other_materials = _dec(label="Other materials (cost, total)")
            labor_hours = _dec(label="Labor hours per piece")
            setup_hours = _dec(label="Setup / design hours (once)")
            machine = forms.ModelChoiceField(_machines(), required=False)
            machine_hours = _dec(label="Machine hours per piece")

        return GenericForm

    def estimate(self, data, rates):
        qty = data["quantity"]
        b = _Builder(data["description"], qty, rates)
        material = data.get("material")
        if material:
            unit = data.get("material_unit") or material.unit
            b.material(material, (data.get("material_quantity") or ZERO) * qty, unit)
        if other := data.get("other_materials"):
            price = other * (1 + rates.markup / 100)
            b._add(
                "materials",
                "Other materials",
                f"{other.normalize():f} + {rates.markup.normalize():f}% markup",
                other,
                price,
            )
        b.labor((data.get("labor_hours") or ZERO) * qty)
        b.labor(data.get("setup_hours") or ZERO, "Setup / design")
        b.machine(data.get("machine"), (data.get("machine_hours") or ZERO) * qty)
        return b.finish()


class PrintEstimator(Estimator):
    """A 3D print: its filament and hours as the slicer gives them, shared among
    the pieces a print makes; or, before it's sliced, its model's volume
    weighed by the filament's density and printed at the shop's rate. A G-code
    or sliced 3MF fills in the first, a 3D model the second (0.12.2)."""

    key = "print3d"
    name = "3D printing"
    description = (
        "Filament and print hours from the slicer, or the model's volume; the printer's rate "
        "and a failure allowance. A G-code, a sliced 3MF or a 3D model fills it in."
    )
    reads = frozenset({"sliced", "model"})

    def form_class(self):
        class PrintForm(Sectioned, forms.Form):
            sections = (
                ("From the slicer", ("grams", "print_hours", "pieces_per_print")),
                ("…or from the model", ("volume", "solid_pct", "print_rate")),
                ("Allowances and labor", ("failure_pct", "post_hours", "setup_hours")),
            )

            description = forms.CharField(max_length=300)
            quantity = _dec(label="Quantity (pieces)", min_value=1, initial=1, required=True)
            material = forms.ModelChoiceField(_materials("filament"), label="Filament / resin")
            machine = forms.ModelChoiceField(_machines("printer_3d"), label="Printer")
            # Lines estimated before 0.12.2 have these per piece, and no pieces
            # per print: one, so they price as they did.
            grams = _dec(label="Filament per print (g)")
            print_hours = _dec(label="Print hours per print")
            pieces_per_print = _dec(
                label="Pieces per print",
                min_value=1,
                initial=1,
                help_text="When one print makes several pieces, its filament and hours are "
                "shared among them.",
            )
            volume = _dec(
                label="Model volume per piece (cm³)",
                help_text="Used when the filament above is left at 0: weighed by the "
                "filament's density.",
            )
            solid_pct = _dec(
                label="Printed solid (%)",
                initial=40,
                max_value=100,
                help_text="How much of the model is plastic, walls and infill: about 30 to 50 "
                "for most parts, 100 for a solid one.",
            )
            print_rate = _dec(
                label="Print rate (grams per hour)",
                help_text="Used when the print hours are left at 0. From a print you've done: "
                "its grams divided by its hours.",
            )
            failure_pct = _dec(label="Failure allowance (%)", initial=10, max_value=100)
            post_hours = _dec(label="Post-processing hours per piece")
            setup_hours = _dec(label="Setup / slicing hours (once)")

            def clean(self):
                data = super().clean()
                material = data.get("material")
                if not data.get("grams"):
                    if not data.get("volume"):
                        self.add_error(
                            "grams", "Give the filament per print, or the model's volume below."
                        )
                    elif not data.get("solid_pct"):
                        self.add_error("solid_pct", "Give how much of the model is printed solid.")
                    elif material is not None and not material.density_g_cm3:
                        self.add_error(
                            "material",
                            "This filament has no density, so the model's volume can't be "
                            "weighed: give it one (PLA is about 1.24 g/cm³), or enter the grams.",
                        )
                if not data.get("print_hours") and not data.get("print_rate"):
                    self.add_error("print_hours", "Give the print hours, or a print rate below.")
                return data

        return PrintForm

    def estimate(self, data, rates):
        qty = data["quantity"]
        allowance = 1 + (data.get("failure_pct") or ZERO) / 100
        per_print = data.get("pieces_per_print") or D(1)
        material = data["material"]
        b = _Builder(data["description"], qty, rates)
        if data.get("grams"):
            grams = data["grams"] / per_print * qty
            note = ""
        else:
            density = material.density_g_cm3
            solid = data["solid_pct"] / 100
            grams = data["volume"] * solid * D(density.numerator) / D(density.denominator) * qty
            note = (
                f"{_n(data['volume'])} cm³ × {_n(data['solid_pct'])}% solid × "
                f"{material.density_label}"
            )
        if data.get("print_hours"):
            hours = data["print_hours"] / per_print * qty
        else:
            hours = grams / data["print_rate"]
        b.material(
            material,
            grams * allowance,
            "g",
            label="Material (incl. failure allowance)",
            note=note,
        )
        b.machine(data["machine"], hours * allowance, label="Print time")
        b.labor((data.get("post_hours") or ZERO) * qty, "Post-processing")
        b.labor(data.get("setup_hours") or ZERO, "Setup / slicing")
        return b.finish()

    def from_file(self, takeoff) -> dict:
        out = {}
        if takeoff.print_seconds or takeoff.filament_g:
            if takeoff.filament_g:
                out["grams"] = D(str(takeoff.filament_g)).quantize(D("0.1"))
            if takeoff.print_seconds:
                out["print_hours"] = (D(takeoff.print_seconds) / 3600).quantize(D("0.01"))
            out["pieces_per_print"] = takeoff.pieces or 1
        elif takeoff.volume:
            out["volume"] = (D(str(takeoff.volume)) / 1000).quantize(D("0.01"))
        if out and (filament := _filament_named(takeoff.filament)):
            out["material"] = filament
        return out


def _filament_named(kind: str):
    """The shop's one filament whose name says `kind` ("PLA"), if just one does."""
    if not kind:
        return None
    pattern = rf"(^|[^A-Za-z]){re.escape(kind)}([^A-Za-z]|$)"
    found = list(
        _materials("filament").filter(name__iregex=pattern).values_list("pk", flat=True)[:2]
    )
    return found[0] if len(found) == 1 else None


AREA_UNITS = [("sq_in", "in²"), ("sq_ft", "ft²"), ("sq_mm", "mm²"), ("sq_cm", "cm²")]
LENGTH_UNITS = [("in", "in"), ("ft", "ft"), ("mm", "mm")]
SQUARE = {"in": "sq_in", "ft": "sq_ft", "mm": "sq_mm"}


def _laser_area(material, area: Decimal, area_unit: str) -> tuple[Decimal, str, str] | None:
    """An area of `material` as the quantity to price: (quantity, unit, note).
    The area itself when it converts (sheet goods with a size); for strip
    counted by length, the length that area takes at its width (2 in² of 1 in
    brass strip is 2 in), so a work order plans what's cut. None when neither."""
    if area_unit in material.convertible_units():
        return area, area_unit, ""
    if not (
        units.get(material.unit).dimension == "length"
        and material.width
        and material.dimension_unit
    ):
        return None
    mm = units.canonical(area, area_unit) / units.canonical(material.width, material.dimension_unit)
    note = (
        f"{_n(area)} {units.get(area_unit).label} at "
        f"{material.dimension_label(material.width)} "
        f"{units.get(material.dimension_unit).label} wide"
    )
    return units.convert(mm, "mm", material.unit), material.unit, note


class LaserEstimator(Estimator):
    key = "laser"
    name = "Laser cutting / engraving"
    description = "Material by area or whole pieces, cut and engrave time, machine rate."
    #: What a laser cuts or engraves: sheet goods, metal stock (brass strip),
    #: lumber, hardware and blanks (a tumbler); not filament or finishes.
    material_categories = ("sheet", "metal", "lumber", "hardware", "other")

    def form_class(self):
        class LaserForm(Sectioned, forms.Form):
            sections = (
                ("Material", ("material", "area", "area_unit", "sheets", "waste_pct")),
                (
                    "Cutting",
                    ("cut_minutes", "cut_length", "cut_speed", "pierces", "pierce_seconds"),
                ),
                (
                    "Engraving",
                    ("engrave_minutes", "engrave_width", "engrave_height", "engrave_rate"),
                ),
                ("Handling and setup", ("labor_minutes", "setup_minutes")),
            )

            description = forms.CharField(max_length=300)
            quantity = _dec(label="Quantity (pieces)", min_value=1, initial=1, required=True)
            machine = forms.ModelChoiceField(_machines("laser"), label="Laser")
            # Not required: lines estimated before 0.12.1 don't have it (inches).
            length_unit = forms.ChoiceField(
                choices=LENGTH_UNITS,
                initial="in",
                label="Units",
                required=False,
                help_text="For the cut length and the engraving's size; speeds per minute.",
            )
            material = MaterialChoiceField(
                self.materials(),
                required=False,
                help_text="Leave blank for customer-supplied. Priced by area when it has a "
                "size, or for strip counted by length, a width; otherwise give whole pieces.",
            )
            area = _dec(label="Material area per piece")
            area_unit = forms.ChoiceField(choices=AREA_UNITS, initial="sq_in")
            # "sheets" from before any material but sheet goods was offered.
            sheets = _dec(
                label="…or whole pieces (total)",
                help_text="Sheets, sticks or blanks, in the material's own unit. Used instead "
                "of area when given.",
            )
            waste_pct = _dec(label="Waste allowance (%)", initial=15, max_value=100)
            cut_minutes = _dec(label="Cut minutes per piece")
            cut_length = _dec(
                label="…or cut length per piece",
                help_text="With the cut speed, gives the cut minutes (added to any above).",
            )
            cut_speed = _dec(label="Cut speed (units per minute)")
            pierces = _dec(label="Pierces per piece")
            pierce_seconds = _dec(label="Seconds per pierce", initial=1)
            engrave_minutes = _dec(label="Engrave minutes per piece")
            engrave_width = _dec(
                label="…or the engraving's width",
                help_text="The box around what's engraved on a piece. With its height and the "
                "engrave rate, gives engrave minutes (added to any above).",
            )
            engrave_height = _dec(label="Engraving's height")
            engrave_rate = _dec(
                label="Engrave rate (square units per minute)",
                help_text="From one you've done: its area divided by the minutes it took.",
            )
            labor_minutes = _dec(label="Handling / weeding minutes per piece")
            setup_minutes = _dec(label="Setup / design minutes (once)")

            def clean(self):
                data = super().clean()
                material = data.get("material")
                if (
                    material
                    and not data.get("sheets")
                    and data.get("area")
                    and _laser_area(material, data["area"], data.get("area_unit") or "sq_in")
                    is None
                ):
                    self.add_error(
                        "area",
                        f"{material} can't be priced by area: enter whole pieces instead, "
                        "or give the material its size (its width, for stock counted by "
                        "length).",
                    )
                if data.get("cut_length") and not data.get("cut_speed"):
                    self.add_error("cut_speed", "Give the cut speed for the cut length.")
                width, height = data.get("engrave_width"), data.get("engrave_height")
                if bool(width) != bool(height):
                    self.add_error(
                        "engrave_height" if width else "engrave_width",
                        "Give both the engraving's width and its height.",
                    )
                elif width and not data.get("engrave_rate"):
                    self.add_error("engrave_rate", "Give the engrave rate for the engraving.")
                return data

        return LaserForm

    def estimate(self, data, rates):
        qty = data["quantity"]
        b = _Builder(data["description"], qty, rates)
        material = data.get("material")
        if material:
            if data.get("sheets"):
                b.material(material, data["sheets"], material.unit, label="Material (pieces)")
            elif data.get("area"):
                waste = 1 + (data.get("waste_pct") or ZERO) / 100
                priced = _laser_area(material, data["area"] * qty * waste, data["area_unit"])
                if priced is None:  # its size changed since: as before, refused
                    priced = (data["area"] * qty * waste, data["area_unit"], "")
                amount, unit, note = priced
                b.material(material, amount, unit, label="Material (incl. waste)", note=note)
        per_piece = (data.get("cut_minutes") or ZERO) + (data.get("engrave_minutes") or ZERO)
        if data.get("cut_length") and data.get("cut_speed"):
            per_piece += data["cut_length"] / data["cut_speed"]
            per_piece += (data.get("pierces") or ZERO) * (data.get("pierce_seconds") or ZERO) / 60
        if data.get("engrave_width") and data.get("engrave_height") and data.get("engrave_rate"):
            per_piece += data["engrave_width"] * data["engrave_height"] / data["engrave_rate"]
        b.machine(data["machine"], per_piece * qty / HOUR, label="Laser time")
        b.labor((data.get("labor_minutes") or ZERO) * qty / HOUR, "Handling")
        b.labor((data.get("setup_minutes") or ZERO) / HOUR, "Setup / design")
        return b.finish()

    def from_file(self, takeoff) -> dict:
        if not takeoff.blank:
            return {}
        unit = takeoff.unit if takeoff.unit in ("in", "mm") else "in"
        w, h = takeoff.blank
        out = {
            "area": _area_from_mm2(w * h, unit),
            "area_unit": SQUARE[unit],
            "length_unit": unit,
        }
        if takeoff.cut_length:
            out["cut_length"] = _from_mm(takeoff.cut_length, unit)
            out["pierces"] = takeoff.pierces or 0
        if material := _sheet_material(takeoff, self.materials()):
            out["material"] = material
        return out


class CuttingEstimator(Estimator):
    key = "cutting"
    material_categories = ("sheet", "metal")
    name = "Profile cutting (plasma, CNC, laser)"
    description = (
        "Parts cut from sheet or plate: material by the part's rectangle, cutting priced by "
        "machine time or per inch and per pierce."
    )

    def form_class(self):
        class CuttingForm(forms.Form):
            description = forms.CharField(max_length=300)
            quantity = _dec(label="Quantity (pieces)", min_value=1, initial=1, required=True)
            machine = forms.ModelChoiceField(_machines("plasma", "cnc", "laser"))
            material = MaterialChoiceField(
                self.materials(),
                required=False,
                help_text="Leave blank for customer-supplied.",
            )
            length_unit = forms.ChoiceField(choices=LENGTH_UNITS, initial="in", label="Units")
            part_length = _dec(label="Part length", help_text="The rectangle it is cut from.")
            part_width = _dec(label="Part width")
            waste_pct = _dec(label="Waste allowance (%)", initial=15, max_value=100)
            cut_length = _dec(label="Cut length per piece", required=True)
            pierces = _dec(label="Pierces per piece", initial=1)
            pricing = forms.ChoiceField(
                label="Price cutting by",
                choices=[("time", "Machine time"), ("length", "Per inch and per pierce")],
                initial="time",
            )
            feed_rate = _dec(
                label="Feed rate (units per minute)",
                help_text="Needed for machine time; also costs per-inch pricing.",
            )
            pierce_seconds = _dec(label="Seconds per pierce", initial=1)
            price_per_length = _dec(label="Price per unit of cut length")
            price_per_pierce = _dec(label="Price per pierce")
            handling_minutes = _dec(label="Handling / deburring minutes per piece")
            cad_hours = _dec(label="CAD/CAM and setup hours (once)")

            def clean(self):
                data = super().clean()
                if data.get("pricing") == "time" and not data.get("feed_rate"):
                    self.add_error("feed_rate", "Machine-time pricing needs the feed rate.")
                if data.get("pricing") == "length" and not (
                    data.get("price_per_length") or data.get("price_per_pierce")
                ):
                    self.add_error("price_per_length", "Give a price per unit of length or pierce.")
                if data.get("material") and not (
                    data.get("part_length") and data.get("part_width")
                ):
                    self.add_error("part_length", "Give the part's length and width to price it.")
                return data

        return CuttingForm

    def estimate(self, data, rates):
        qty = data["quantity"]
        unit = data.get("length_unit") or "in"
        b = _Builder(data["description"], qty, rates)
        material = data.get("material")
        if material and data.get("part_length") and data.get("part_width"):
            waste = 1 + (data.get("waste_pct") or ZERO) / 100
            area = data["part_length"] * data["part_width"] * qty * waste
            b.material(material, area, SQUARE[unit], label="Material (incl. waste)")

        _cutting(
            b,
            machine=data["machine"],
            cut=data["cut_length"] * qty,
            pierces=(data.get("pierces") or ZERO) * qty,
            unit=unit,
            data=data,
        )
        b.labor((data.get("handling_minutes") or ZERO) * qty / HOUR, "Handling / deburring")
        b.labor(data.get("cad_hours") or ZERO, "CAD/CAM and setup")
        return b.finish()

    def from_file(self, takeoff) -> dict:
        if not takeoff.cut_length:
            return {}
        unit = takeoff.unit if takeoff.unit in ("in", "mm") else "in"
        w, h = takeoff.blank
        out = {
            "length_unit": unit,
            "part_length": _from_mm(max(w, h), unit),
            "part_width": _from_mm(min(w, h), unit),
            "cut_length": _from_mm(takeoff.cut_length, unit),
            "pierces": takeoff.pierces or 0,
        }
        if material := _sheet_material(takeoff, self.materials()):
            out["material"] = material
        return out


class MetalFabEstimator(Estimator):
    """A sheet metal part, cut, bent, welded and finished (0.12.1): the blank's
    material (and its weight), its cutting through the profile cutting pricing,
    bends on a brake, welds by time or length, and a coat by its area. A STEP
    part's flat pattern or a DXF fills it in."""

    key = "metal"
    material_categories = ("sheet", "metal")
    name = "Metal fabrication (cut, bend, weld, finish)"
    description = (
        "A sheet metal part: material from its blank, cutting by time or length, bends on a "
        "brake, welds and a finish by area. A STEP part's flat pattern or a DXF fills it in."
    )

    def form_class(self):
        from .models import QuoteSettings

        weld_default = QuoteSettings.load().weld_pricing

        class MetalForm(Sectioned, forms.Form):
            sections = (
                (
                    "Blank and material",
                    (
                        "length_unit",
                        "blank_length",
                        "blank_width",
                        "blank_area",
                        "material",
                        "waste_pct",
                    ),
                ),
                (
                    "Cutting",
                    (
                        "cutter",
                        "cut_length",
                        "pierces",
                        "pricing",
                        "feed_rate",
                        "pierce_seconds",
                        "price_per_length",
                        "price_per_pierce",
                    ),
                ),
                ("Bending", ("brake", "bends", "seconds_per_bend", "brake_setup_minutes")),
                (
                    "Welding",
                    (
                        "weld_length",
                        "weld_pricing",
                        "welder",
                        "weld_speed",
                        "price_per_weld",
                        "fit_minutes",
                    ),
                ),
                ("Finish", ("finish", "finish_area", "finish_minutes")),
                ("Everything else", ("hardware", "handling_minutes", "setup_hours")),
            )

            description = forms.CharField(max_length=300)
            quantity = _dec(label="Quantity (pieces)", min_value=1, initial=1, required=True)
            length_unit = forms.ChoiceField(
                choices=LENGTH_UNITS,
                initial="in",
                label="Units",
                help_text="Every length here, speeds per minute, and areas in its square.",
            )
            blank_length = _dec(label="Blank length", help_text="The rectangle it's cut from.")
            blank_width = _dec(label="Blank width")
            blank_area = _dec(
                label="Blank area",
                help_text="Its own area, less holes: for its weight. Left at 0, the rectangle's.",
            )
            material = MaterialChoiceField(
                self.materials(),
                required=False,
                help_text="Leave blank for customer-supplied. Priced by the blank's rectangle: "
                "a sheet by its size, metal bought by weight by its thickness and density.",
            )
            waste_pct = _dec(label="Waste allowance (%)", initial=15, max_value=100)
            cutter = forms.ModelChoiceField(
                _machines("laser", "plasma", "cnc"),
                required=False,
                label="Cut on",
                help_text="Leave blank if it's cut elsewhere.",
            )
            cut_length = _dec(label="Cut length per piece")
            pierces = _dec(label="Pierces per piece")
            pricing = forms.ChoiceField(
                label="Price cutting by",
                choices=[("time", "Machine time"), ("length", "Per unit of length and pierce")],
                initial="time",
            )
            feed_rate = _dec(label="Feed rate (units per minute)")
            pierce_seconds = _dec(label="Seconds per pierce", initial=1)
            price_per_length = _dec(label="Price per unit of cut length")
            price_per_pierce = _dec(label="Price per pierce")
            brake = forms.ModelChoiceField(
                _machines("brake"),
                required=False,
                help_text="Its machine rate, plus the time as labor. Leave blank for labor only.",
            )
            bends = _dec(label="Bends per piece")
            seconds_per_bend = _dec(label="Seconds per bend", initial=20)
            brake_setup_minutes = _dec(label="Brake setup minutes (once)")
            weld_length = _dec(label="Weld length per piece")
            weld_pricing = forms.ChoiceField(
                label="Price welds by",
                choices=[
                    ("time", "Time: labor and the welder's rate"),
                    ("length", "A price per unit of length"),
                ],
                initial=weld_default,
            )
            welder = forms.ModelChoiceField(_machines("welder"), required=False)
            weld_speed = _dec(label="Weld speed (units per minute)")
            price_per_weld = _dec(label="Price per unit of weld length")
            fit_minutes = _dec(label="Fit-up minutes per piece")
            finish = forms.ModelChoiceField(
                _materials("finish"),
                required=False,
                help_text="Powder coat or paint, priced by area (per ft², say).",
            )
            finish_area = _dec(
                label="Area to finish per piece",
                help_text="From a 3D model its surface; from a flat pattern both sides of "
                "the blank.",
            )
            finish_minutes = _dec(label="Finish prep and handling minutes per piece")
            hardware = _dec(label="Hardware and other materials (cost, total)")
            handling_minutes = _dec(label="Handling and deburring minutes per piece")
            setup_hours = _dec(label="CAD/CAM and setup hours (once)")

            def clean(self):
                data = super().clean()
                unit = data.get("length_unit") or "in"
                square = SQUARE[unit]
                material = data.get("material")
                if material is not None:
                    if not (data.get("blank_length") and data.get("blank_width")):
                        self.add_error("blank_length", "Give the blank's size to price it.")
                    elif square not in material.convertible_units():
                        self.add_error(
                            "material",
                            f"{material} can't be priced by area: give it a sheet size, or "
                            "(bought by weight) a thickness and density.",
                        )
                finish = data.get("finish")
                if (
                    finish is not None
                    and data.get("finish_area")
                    and square not in finish.convertible_units()
                ):
                    self.add_error("finish", f"{finish} isn't priced by area (per ft², say).")
                if data.get("cut_length") and data.get("cutter"):
                    if data.get("pricing") == "time" and not data.get("feed_rate"):
                        self.add_error("feed_rate", "Machine-time pricing needs the feed rate.")
                    if data.get("pricing") == "length" and not (
                        data.get("price_per_length") or data.get("price_per_pierce")
                    ):
                        self.add_error(
                            "price_per_length", "Give a price per unit of length or pierce."
                        )
                if data.get("weld_length"):
                    if data.get("weld_pricing") == "time" and not data.get("weld_speed"):
                        self.add_error("weld_speed", "Pricing welds by time needs the speed.")
                    if data.get("weld_pricing") == "length" and not data.get("price_per_weld"):
                        self.add_error("price_per_weld", "Give the price per unit of length.")
                return data

        return MetalForm

    def estimate(self, data, rates):
        qty = data["quantity"]
        unit = data.get("length_unit") or "in"
        square = SQUARE[unit]
        b = _Builder(data["description"], qty, rates)

        material = data.get("material")
        length, width = data.get("blank_length") or ZERO, data.get("blank_width") or ZERO
        if material and length and width:
            waste = 1 + (data.get("waste_pct") or ZERO) / 100
            own = data.get("blank_area") or length * width
            weight = material.weight_of(own * qty, square)
            note = f"{_n(weight.quantize(D('0.01')))} lb" if weight else ""
            b.material(
                material,
                length * width * qty * waste,
                square,
                label="Material (incl. waste)",
                note=note,
            )

        cutter = data.get("cutter")
        if cutter and data.get("cut_length"):
            _cutting(
                b,
                machine=cutter,
                cut=data["cut_length"] * qty,
                pierces=(data.get("pierces") or ZERO) * qty,
                unit=unit,
                data=data,
            )

        bends = (data.get("bends") or ZERO) * qty
        if bends:
            hours = bends * (data.get("seconds_per_bend") or ZERO) / 3600
            b.machine(data.get("brake"), hours, label="Bending")
            b.labor(hours, f"Bending ({_n(bends)} bends)")
        b.labor((data.get("brake_setup_minutes") or ZERO) / HOUR, "Brake setup")

        welds = (data.get("weld_length") or ZERO) * qty
        if welds:
            if data.get("weld_pricing") == "length":
                per = data.get("price_per_weld") or ZERO
                price = welds * per
                b._add("labor", "Welding", f"{_n(welds)} {unit} × {_n(per)}", price, price)
            else:
                hours = welds / (data.get("weld_speed") or D(1)) / HOUR
                b.machine(data.get("welder"), hours, label="Welding")
                b.labor(hours, "Welding")
        b.labor((data.get("fit_minutes") or ZERO) * qty / HOUR, "Fit-up")

        finish, area = data.get("finish"), data.get("finish_area") or ZERO
        if finish and area:
            b.material(finish, area * qty, square, label="Finish")
        b.labor((data.get("finish_minutes") or ZERO) * qty / HOUR, "Finish prep and handling")

        if hardware := data.get("hardware"):
            price = hardware * (1 + rates.markup / 100)
            b._add(
                "materials",
                "Hardware and other materials",
                f"{_n(hardware)} + {rates.markup.normalize():f}% markup",
                hardware,
                price,
            )
        b.labor((data.get("handling_minutes") or ZERO) * qty / HOUR, "Handling and deburring")
        b.labor(data.get("setup_hours") or ZERO, "CAD/CAM and setup")
        return b.finish()

    def from_file(self, takeoff) -> dict:
        unit = takeoff.unit if takeoff.unit in ("in", "mm") else "in"
        out = {"length_unit": unit}
        if takeoff.blank:
            w, h = takeoff.blank
            out["blank_length"] = _from_mm(max(w, h), unit)
            out["blank_width"] = _from_mm(min(w, h), unit)
        if takeoff.area:
            out["blank_area"] = _area_from_mm2(takeoff.area, unit)
        if takeoff.cut_length:
            out["cut_length"] = _from_mm(takeoff.cut_length, unit)
            out["pierces"] = takeoff.pierces or 0
        if takeoff.bends:
            out["bends"] = len(takeoff.bends)
        if takeoff.surface:
            out["finish_area"] = _area_from_mm2(takeoff.surface, unit)
        elif takeoff.area:
            out["finish_area"] = _area_from_mm2(2 * takeoff.area, unit)
        if material := _sheet_material(takeoff, self.materials()):
            out["material"] = material
        return out if len(out) > 1 else {}


_FRACTION = re.compile(r"^\s*(?:(\d+(?:\.\d+)?)(?:\s+|\s*-\s*))?(\d+)\s*/\s*(\d+)\s*$")


class LengthField(forms.DecimalField):
    """A length as a woodworker writes it: 30.5, 30-1/2, 30 1/2 or 3/4 (0.12.3)."""

    def __init__(self, **kw):
        kw.setdefault("required", False)
        kw.setdefault("min_value", 0)
        super().__init__(max_digits=12, decimal_places=4, **kw)
        self.widget = forms.TextInput(attrs={"inputmode": "decimal", "autocomplete": "off"})

    def to_python(self, value):
        if isinstance(value, str) and (match := _FRACTION.match(value)):
            whole, num, den = match.groups()
            if int(den) == 0:
                raise forms.ValidationError("A fraction can't be over 0.")
            value = (D(whole or 0) + D(num) / D(den)).quantize(D("0.0001"))
            return D(f"{value.normalize():f}")  # 30.5, not 30.5000
        return super().to_python(value)


def _mm(value, unit: str) -> Decimal:
    factor = units.get(unit).factor
    return D(value) * D(factor.numerator) / D(factor.denominator)


def _per(unit: str, mm_value: Decimal) -> Decimal:
    factor = units.get(unit).factor
    return mm_value * D(factor.denominator) / D(factor.numerator)


def _wood_measure(material) -> str | None:
    """How a cut list's material is priced: "board_ft" (lumber by the board foot
    or any volume), "length" (lumber by the foot or the stick), "area" (sheet
    goods), or None when it can't be."""
    can = material.convertible_units()
    if "board_ft" in can:
        return "board_ft"
    if material.category == Material.Category.LUMBER and "in" in can:
        return "length"
    if "sq_in" in can:
        return "area"
    if "in" in can:
        return "length"
    return None


class WoodEstimator(Estimator):
    """Woodworking from a cut list (0.12.3): each part's size and material, for
    one piece. Lumber by the board foot at the thickness it's bought in (a 3/4
    in part from 4/4 stock is an inch thick), or by its length; sheet goods by
    area, or in whole sheets; each with a waste allowance. A finish by the parts'
    surface area, machine time, labor and hardware."""

    key = "wood"
    material_categories = ("lumber", "sheet")
    name = "Woodworking (cut list)"
    description = (
        "A cut list of parts: lumber by the board foot or length and sheet goods by area, "
        "with waste; a finish by the parts' surface; machine time, labor and hardware."
    )

    def form_class(self):
        materials = self.materials()

        class PartForm(forms.Form):
            count = forms.IntegerField(label="Count", min_value=1)
            name = forms.CharField(label="Part", max_length=80, required=False)
            length = LengthField(label="Length", required=True)
            width = LengthField(label="Width", required=True)
            thickness = LengthField(label="Thickness")
            material = MaterialChoiceField(
                materials, label="Material", required=False, empty_label="— none —"
            )

            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                for each in self.fields.values():
                    each.widget.attrs["aria-label"] = each.label

        class PartRows(forms.BaseFormSet):
            help = (
                "One piece's parts, in the units above. Fractions are fine (30-1/2, 3/4). "
                "Thickness is needed only for lumber that doesn't have its own, and for the "
                "edges in the finish's area."
            )
            add_label = "Add part"

            def initial_form_count(self):
                # Every row may be left blank: a part cleared out is dropped.
                return 0 if self.is_bound else super().initial_form_count()

        Rows = forms.formset_factory(PartForm, formset=PartRows, extra=3)

        class WoodForm(Sectioned, forms.Form):
            sections = (
                ("Cut list", "parts"),
                ("Material allowances", ("lumber_waste_pct", "sheet_waste_pct", "whole_sheets")),
                (
                    "Machine and labor",
                    (
                        "machine",
                        "machine_hours",
                        "cutting_hours",
                        "assembly_hours",
                        "setup_hours",
                    ),
                ),
                (
                    "Finish",
                    ("finish", "coats", "coverage", "coverage_unit", "finishing_hours"),
                ),
                ("Everything else", ("hardware",)),
            )

            description = forms.CharField(max_length=300)
            quantity = _dec(label="Quantity (pieces)", min_value=1, initial=1, required=True)
            length_unit = forms.ChoiceField(
                choices=LENGTH_UNITS,
                initial="in",
                label="Units",
                required=False,
                help_text="For the cut list.",
            )
            lumber_waste_pct = _dec(
                label="Lumber waste (%)",
                initial=25,
                max_value=500,
                help_text="Defects, checks, edging and offcuts: often 20 to 40.",
            )
            sheet_waste_pct = _dec(label="Sheet goods waste (%)", initial=15, max_value=500)
            whole_sheets = forms.BooleanField(
                label="Charge sheet goods in whole sheets",
                required=False,
                help_text="The parts' area with waste, rounded up to the sheets it takes.",
            )
            machine = forms.ModelChoiceField(_machines(), required=False)
            machine_hours = _dec(label="Machine hours per piece")
            cutting_hours = _dec(label="Milling and cutting hours per piece")
            assembly_hours = _dec(label="Assembly hours per piece")
            setup_hours = _dec(label="Setup / design hours (once)")
            finish = forms.ModelChoiceField(
                _materials("finish"),
                required=False,
                help_text="Priced by the parts' surface: both faces, and edges with a thickness.",
            )
            coats = _dec(label="Coats", initial=1, min_value=0)
            coverage = _dec(
                label="Coverage (area per unit of the finish)",
                help_text="From the can: Danish oil covers about 500 sq ft a gallon. Not needed "
                "for a finish priced by area.",
            )
            coverage_unit = forms.ChoiceField(
                choices=[("sq_ft", "ft²"), ("sq_m", "m²")],
                initial="sq_ft",
                label="Coverage in",
                required=False,
            )
            finishing_hours = _dec(label="Sanding and finishing hours per piece")
            hardware = _dec(label="Hardware (cost per piece)")

            def __init__(self, data=None, *args, **kwargs):
                if data is not None and isinstance(data.get("parts"), list):
                    data = _rows_data(data, "parts", "part")
                super().__init__(data, *args, **kwargs)
                initial_parts = _as_written(
                    (self.initial or {}).get("parts"),
                    (self.initial or {}).get("length_unit") or "in",
                )
                # Bound, a row's values are what was posted, never the line's.
                self.parts = Rows(
                    data, initial=None if data is not None else initial_parts, prefix="part"
                )
                if data is None and initial_parts:
                    self.parts.extra = 1

            def clean(self):
                data = super().clean()
                if not self.parts.is_valid():
                    raise forms.ValidationError("Check the cut list.")
                rows = [f for f in self.parts.forms if f.cleaned_data]
                if not rows:
                    raise forms.ValidationError("Give the cut list at least one part.")
                for row in rows:
                    material = row.cleaned_data.get("material")
                    if material is None:
                        continue
                    how = _wood_measure(material)
                    if how is None:
                        row.add_error(
                            "material",
                            "Can't be priced by the board foot, area or length: give it a size, "
                            "or count it in one of those.",
                        )
                    elif (
                        how == "board_ft"
                        and material.thickness is None
                        and not row.cleaned_data.get("thickness")
                    ):
                        row.add_error(
                            "thickness", "Give its thickness: the lumber doesn't have one."
                        )
                if any(row.errors for row in rows):
                    raise forms.ValidationError("Check the cut list.")
                data["parts"] = [row.cleaned_data for row in rows]
                finish = data.get("finish")
                if (
                    finish is not None
                    and "sq_in" not in finish.convertible_units()
                    and not data.get("coverage")
                ):
                    self.add_error(
                        "coverage",
                        "Give the finish's coverage: it isn't priced by area.",
                    )
                return data

        return WoodForm

    def estimate(self, data, rates):
        qty = data["quantity"]
        unit = data.get("length_unit") or "in"
        b = _Builder(data["description"], qty, rates)
        parts = data.get("parts") or []
        groups: dict = {}
        surface_mm2 = ZERO
        for part in parts:
            n = D(part["count"])
            length, width = _mm(part["length"], unit), _mm(part["width"], unit)
            material = part.get("material")
            own = _mm(part["thickness"], unit) if part.get("thickness") else None
            thick = own
            if thick is None and material is not None and material.thickness is not None:
                thick = _mm(material.thickness, material.thickness_unit or "in")
            faces = 2 * length * width + (2 * (length + width) * thick if thick else ZERO)
            surface_mm2 += n * faces
            if material is not None:
                groups.setdefault(material.pk, (material, []))[1].append((part, n, length, width))

        lumber_waste = 1 + (data.get("lumber_waste_pct") or ZERO) / 100
        sheet_waste = 1 + (data.get("sheet_waste_pct") or ZERO) / 100
        for material, rows in groups.values():
            how = _wood_measure(material)
            names = ", ".join(dict.fromkeys(p["name"] for p, *_ in rows if p.get("name")))
            if how == "board_ft":
                bought = (
                    _mm(material.thickness, material.thickness_unit or "in")
                    if material.thickness is not None
                    else None
                )
                ml = sum(
                    (
                        n * length * width * _stock_thickness(bought, p, unit) / 1000
                        for p, n, length, width in rows
                    ),
                    ZERO,
                )
                board_ft = ml / D("2359.737216") * qty * lumber_waste
                note = f"{_n(data.get('lumber_waste_pct') or ZERO)}% waste"
                b.material(
                    material,
                    board_ft,
                    "board_ft",
                    label=f"Lumber{': ' + names if names else ''}",
                    note=note,
                )
            elif how == "length":
                mm = sum((n * length for p, n, length, width in rows), ZERO) * qty * lumber_waste
                b.material(
                    material,
                    _per(unit, mm),
                    unit,
                    label=f"Lumber{': ' + names if names else ''}",
                    note=f"{_n(data.get('lumber_waste_pct') or ZERO)}% waste",
                )
            elif how == "area":
                mm2 = sum((n * length * width for p, n, length, width in rows), ZERO)
                mm2 *= qty * sheet_waste
                label = f"Sheet goods{': ' + names if names else ''}"
                waste_note = f"{_n(data.get('sheet_waste_pct') or ZERO)}% waste"
                sheet = material.sheet_area_sq_mm
                if data.get("whole_sheets") and sheet and material.unit in ("sheet", "each"):
                    sheets = math.ceil(mm2 / D(str(sheet)))
                    area = _per(SQUARE[unit], mm2).quantize(D("0.01"))
                    b.material(
                        material,
                        D(sheets),
                        material.unit,
                        label=label,
                        note=f"{_n(area)} {units.get(SQUARE[unit]).label} with "
                        f"{waste_note}, in whole sheets",
                    )
                else:
                    b.material(material, _per(SQUARE[unit], mm2), SQUARE[unit], label=label,
                               note=waste_note)  # fmt: skip

        if (finish := data.get("finish")) is not None and surface_mm2:
            coats = data.get("coats") or ZERO
            area_mm2 = surface_mm2 * qty
            if "sq_in" in finish.convertible_units():
                b.material(
                    finish,
                    _per(SQUARE[unit], area_mm2 * coats),
                    SQUARE[unit],
                    label="Finish",
                    note=f"{_n(coats)} coat{'s' if coats != 1 else ''}",
                )
            elif data.get("coverage"):
                cover_unit = data.get("coverage_unit") or "sq_ft"
                area = _per(cover_unit, area_mm2)
                b.material(
                    finish,
                    area * coats / data["coverage"],
                    finish.unit,
                    label="Finish",
                    note=f"{_n(area.quantize(D('0.01')))} {units.get(cover_unit).label} × "
                    f"{_n(coats)} coat{'s' if coats != 1 else ''} at "
                    f"{_n(data['coverage'])} {units.get(cover_unit).label} a "
                    f"{units.get(finish.unit).label}",
                )

        if hardware := data.get("hardware"):
            cost = hardware * qty
            b._add(
                "materials",
                "Hardware",
                f"{_n(hardware)} × {_n(qty)} + {rates.markup.normalize():f}% markup",
                cost,
                cost * (1 + rates.markup / 100),
            )
        b.machine(data.get("machine"), (data.get("machine_hours") or ZERO) * qty)
        b.labor((data.get("cutting_hours") or ZERO) * qty, "Milling and cutting")
        b.labor((data.get("assembly_hours") or ZERO) * qty, "Assembly")
        b.labor((data.get("finishing_hours") or ZERO) * qty, "Sanding and finishing")
        b.labor(data.get("setup_hours") or ZERO, "Setup / design")
        return b.finish()


def _as_written(parts, unit: str):
    """A saved cut list's sizes as a woodworker writes them: 16-1/8, not 16.125."""
    if not parts:
        return parts
    out = []
    for part in parts:
        part = dict(part)
        for key in ("length", "width", "thickness"):
            if part.get(key) not in (None, ""):
                part[key] = units.length_label(D(str(part[key])), unit)
        out.append(part)
    return out


def _stock_thickness(bought, part, unit) -> Decimal:
    """The lumber a part takes, through its thickness (mm): the thickness it's
    bought in, so a 3/4 in part from 4/4 is an inch; a part thicker than that is
    glued up from layers of it, so a 2-1/4 in leg from 4/4 is three. Lumber with
    no thickness of its own goes by the part's."""
    own = _mm(part["thickness"], unit) if part.get("thickness") else None
    if bought is None:
        return own
    if own is None or own <= bought:
        return bought
    return bought * math.ceil(own / bought)


def _rows_data(data: dict, key: str, prefix: str) -> dict:
    """Inputs with rows as a list (stored on a line, or sent to the API) as a
    form's posted data: the formset's numbered fields and counts."""
    out = {k: v for k, v in data.items() if k != key}
    rows = data.get(key) or []
    out[f"{prefix}-TOTAL_FORMS"] = str(len(rows))
    out[f"{prefix}-INITIAL_FORMS"] = "0"
    for i, row in enumerate(rows):
        for name, value in (row or {}).items():
            out[f"{prefix}-{i}-{name}"] = "" if value is None else value
    return out


ESTIMATORS: dict[str, Estimator] = {
    e.key: e
    for e in (
        GenericEstimator(),
        PrintEstimator(),
        LaserEstimator(),
        CuttingEstimator(),
        MetalFabEstimator(),
        WoodEstimator(),
    )
}

#: Always offered: anything without an estimator of its own fits it.
ALWAYS = "generic"


def offered() -> list[Estimator]:
    """The estimators this shop uses (Quote settings, 0.12.1), in order. A line
    made with one turned off still shows, edits and turns into a quote."""
    from .models import QuoteSettings

    off = set(QuoteSettings.load().estimators_off) - {ALWAYS}
    return [e for e in ESTIMATORS.values() if e.key not in off]


def is_offered(key: str) -> bool:
    return any(e.key == key for e in offered())

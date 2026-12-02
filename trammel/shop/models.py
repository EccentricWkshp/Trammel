"""Machines and the Phase 1 materials price list (SPEC §5, FR-ADM-4, §7.6 note).

Until the stock module exists, quote and job material costs come from this
price list. Phase 2 replaces it with actual lot costs; the estimators ask a
material for its cost per unit, so they will not need to change.
"""

from __future__ import annotations

import re
from decimal import Decimal
from fractions import Fraction

from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.urls import reverse

from trammel.core import units
from trammel.core.models import BaseModel, uuid7
from trammel.core.money import MoneyField, PercentField, RateField, trim_decimal

NONNEG = MinValueValidator(0)


def _squash(text: str) -> str:
    """For comparing names: lower case, no spaces, straight quotes."""
    return "".join(text.lower().replace("”", '"').replace("″", '"').split())


def _says(name: str, *numbers: str) -> bool:
    """Whether `name` has one of `numbers` in it as a whole number: "0.032" in
    "Brass strip 0.032" x 1"", but "1" not in "1/2 in"."""
    squashed = _squash(name)
    for number in numbers:
        if number and re.search(
            rf"(?<![\d./]){re.escape(_squash(number))}(?![\d/]|\.\d)", squashed
        ):
            return True
    return False


SIX_PLACES = Decimal("0.000001")
LENGTH_UNITS = [
    (u.code, u.label)
    for u in units.UNITS.values()
    if u.dimension == "length" and u.code != "linear_ft"
]

#: Densities (0.12.1), each as its exact factor to g/cm³.
DENSITY_UNITS = {
    "lb_in3": ("lb/in³", Fraction(Decimal("453.59237")) / Fraction(Decimal("16.387064"))),
    "g_cm3": ("g/cm³", Fraction(1)),
    "lb_ft3": ("lb/ft³", Fraction(Decimal("453.59237")) / Fraction(Decimal("28316.846592"))),
    "kg_m3": ("kg/m³", Fraction(1, 1000)),
}
DENSITY_CHOICES = [(code, label) for code, (label, _) in DENSITY_UNITS.items()]
#: Common metals, for the form's help.
DENSITY_HINT = (
    "Steel 0.284 lb/in³ (7.85 g/cm³), stainless 0.289 (8.0), aluminum 0.098 (2.70), "
    "brass 0.307 (8.5), copper 0.323 (8.96). Filament in g/cm³: PLA 1.24, PETG 1.27, "
    "ABS 1.04, TPU 1.21."
)


def default_dimension_unit() -> str:
    """The unit a size is in when none is said: the shop's units."""
    from trammel.core.models import BusinessProfile

    return "mm" if BusinessProfile.load().unit_system == "metric" else "in"


def read_size(raw: dict, unit: str = "", thickness_unit: str = "") -> tuple[dict, str, str]:
    """A material's thickness, width and length as typed ("3/16", "1-1/2 in",
    "3 mm", or numbers), and their units.

    Width and length share `unit`: one typed with a value is used when no unit is
    chosen, and converted to the chosen one otherwise. The thickness keeps the
    unit typed with it (3 mm acrylic in 24 × 18 in sheets); a bare number is in
    `thickness_unit`, else the width and length's unit, else the shop's.
    Returns ({field: Decimal | None}, unit, thickness_unit); raises
    ValidationError by field."""
    values, written, errors = {}, {}, {}
    for field, value in raw.items():
        if value is None or (isinstance(value, str) and not value.strip()):
            values[field] = None
            continue
        if isinstance(value, str):
            try:
                values[field], written[field] = units.parse_length(value)
            except ValueError:
                errors[field] = "Enter a size such as 0.125, 1/8, 1-1/2 or 3 mm."
            continue
        values[field] = Decimal(value)
    if errors:
        raise ValidationError(errors)
    sides = [f for f in ("width", "length") if values.get(f) is not None]
    if not sides:
        unit = ""
    elif not unit:
        unit = next((written[f] for f in sides if written.get(f)), "") or default_dimension_unit()
    for field in sides:
        said = written.get(field)
        if said and said != unit:
            values[field] = units.convert(values[field], said, unit).quantize(SIX_PLACES)
    if values.get("thickness") is None:
        thickness_unit = ""
    else:
        thickness_unit = (
            written.get("thickness") or thickness_unit or unit or default_dimension_unit()
        )
    return values, unit, thickness_unit


def unit_locked(material) -> str:
    """Why `material`'s stock unit can't simply be edited, or "" if it can: its
    conversions, and whatever modules keep in that unit (stock), are counted in
    it and would be misread."""
    from . import hooks

    if material.pk is None:
        return ""
    reasons = []
    if MaterialUnit.objects.filter(material_id=material.pk).exists():
        reasons.append("its conversions")
    reasons += hooks.unit_lock_reasons(material)
    if not reasons:
        return ""
    joined = reasons[0] if len(reasons) == 1 else f"{', '.join(reasons[:-1])} and {reasons[-1]}"
    return f"{material.name} has {joined} counted in it."


class Machine(BaseModel):
    """A shop resource with an hourly rate, used by estimators and time tracking."""

    class Kind(models.TextChoices):
        LASER = "laser", "Laser cutter / engraver"
        PRINTER_3D = "printer_3d", "3D printer"
        CNC = "cnc", "CNC router / mill"
        LATHE = "lathe", "Lathe"
        SAW = "saw", "Saw"
        WELDER = "welder", "Welder"
        PLASMA = "plasma", "Plasma cutter"
        BRAKE = "brake", "Brake (press, box and pan, or hand)"
        OTHER = "other", "Other"

    name = models.CharField(max_length=100, unique=True)
    kind = models.CharField(max_length=16, choices=Kind.choices, default=Kind.OTHER)
    group = models.CharField(
        max_length=60,
        blank=True,
        help_text=(
            "Machines in the same group can stand in for each other on the schedule, "
            "such as “FDM printers”. Leave it blank for a machine nothing else can replace."
        ),
    )
    hourly_rate = RateField(
        default=Decimal("0"),
        validators=[MinValueValidator(0)],
        help_text="Charged per hour of machine time, on top of labor.",
    )
    runs_unattended = models.BooleanField(
        "runs unattended",
        default=False,
        help_text="Once started, it runs on its own, overnight or over a weekend (a 3D "
        "printer, say). The schedule starts its machine time in shop hours and lets it run "
        "past closing.",
    )
    is_active = models.BooleanField(
        default=True, help_text="Inactive machines are kept for history but not offered."
    )
    notes = models.TextField(blank=True)

    # Rate calculator inputs (trammel.shop.rates). All optional.
    purchase_cost = MoneyField("purchase price", null=True, blank=True, validators=[NONNEG])
    salvage_value = MoneyField(
        "resale value",
        null=True,
        blank=True,
        validators=[NONNEG],
        help_text="What it should sell for at the end of its life.",
    )
    lifespan_hours = models.PositiveIntegerField(
        "expected life (hours)",
        null=True,
        blank=True,
        help_text="Running hours before it is replaced.",
    )
    annual_hours = models.PositiveIntegerField(
        "hours run per year",
        null=True,
        blank=True,
        help_text="Spreads the yearly fixed costs.",
    )
    maintenance_cost = MoneyField(
        "maintenance cost",
        null=True,
        blank=True,
        validators=[NONNEG],
        help_text="Parts and labor for one service.",
    )
    maintenance_interval_hours = models.PositiveIntegerField(
        "service every (hours)", null=True, blank=True
    )
    #: [{"name", "cost", "life_hours"}] — tubes, nozzles, bits, blades…
    wear_parts = models.JSONField(default=list, blank=True)
    power_kw = models.DecimalField(
        "average power draw (kW)",
        max_digits=7,
        decimal_places=3,
        null=True,
        blank=True,
        validators=[NONNEG],
        help_text="Include chillers, exhaust and dust collection that run with it.",
    )
    consumables_per_hour = RateField(
        "consumables per hour",
        null=True,
        blank=True,
        validators=[NONNEG],
        help_text="Gas, wire, compressed air and the like.",
    )
    annual_fixed_costs = MoneyField(
        "yearly fixed costs",
        null=True,
        blank=True,
        validators=[NONNEG],
        help_text="This machine's insurance, software subscriptions, service contract.",
    )
    failure_pct = PercentField(
        "failure / scrap allowance (%)",
        null=True,
        blank=True,
        help_text="Time lost to failed runs and remakes.",
    )
    markup_pct = PercentField("markup (%)", null=True, blank=True)

    CALCULATOR_FIELDS = (
        "purchase_cost",
        "salvage_value",
        "lifespan_hours",
        "annual_hours",
        "maintenance_cost",
        "maintenance_interval_hours",
        "wear_parts",
        "power_kw",
        "consumables_per_hour",
        "annual_fixed_costs",
        "failure_pct",
        "markup_pct",
    )

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name

    def get_absolute_url(self) -> str:
        return reverse("shop:machine_edit", args=[self.pk])

    def rate_breakdown(self):
        from trammel.core.models import ShopRates

        from .rates import calculate

        inputs = {f: getattr(self, f) for f in self.CALCULATOR_FIELDS}
        return calculate(inputs, ShopRates.load().electricity_rate)

    @property
    def calculated_cost(self) -> Decimal | None:
        """Cost per hour from the rate calculator, or None if it has not been filled in."""
        breakdown = self.rate_breakdown()
        return breakdown.cost if breakdown.has_inputs else None

    @property
    def cost_rate(self) -> Decimal:
        """What an hour of this machine costs the shop; its charge rate if not worked out."""
        cost = self.calculated_cost
        return self.hourly_rate if cost is None else cost


class Vendor(BaseModel):
    """Who the shop buys from (FR-CUS-5). Purchasing builds on this in Phase 2."""

    name = models.CharField(max_length=150)
    contact_name = models.CharField("contact", max_length=150, blank=True)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=40, blank=True)
    website = models.URLField(max_length=300, blank=True)
    account_number = models.CharField(
        "your account number", max_length=60, blank=True, help_text="Your account with them."
    )
    payment_terms = models.CharField(
        max_length=60, blank=True, help_text="e.g. “Net 30”, “Credit card”."
    )
    lead_time_days = models.PositiveSmallIntegerField(
        "typical lead time (days)", null=True, blank=True
    )
    address = models.TextField(blank=True)
    is_active = models.BooleanField(default=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name

    def get_absolute_url(self) -> str:
        return reverse("shop:vendor_edit", args=[self.pk])


class Material(BaseModel):
    """A price-list entry: what a material costs per unit."""

    class Category(models.TextChoices):
        SHEET = "sheet", "Sheet goods"
        LUMBER = "lumber", "Lumber"
        METAL = "metal", "Metal stock"
        FILAMENT = "filament", "3D printing filament / resin"
        HARDWARE = "hardware", "Hardware / fasteners"
        FINISH = "finish", "Finishes / adhesives"
        OTHER = "other", "Other"

    name = models.CharField(max_length=150)
    category = models.CharField(max_length=12, choices=Category.choices, default=Category.OTHER)
    sku = models.CharField("SKU / vendor part number", max_length=64, blank=True)
    vendor = models.ForeignKey(
        Vendor,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="materials",
        help_text="Who you usually buy it from.",
    )
    url = models.URLField(
        "product page", max_length=500, blank=True, help_text="Where to look it up or reorder."
    )
    unit = models.CharField(
        "stock unit",
        max_length=12,
        choices=units.UNIT_CHOICES,
        default="each",
        help_text="What it is counted in, and what its cost is per.",
    )
    unit_cost = RateField("cost per unit", default=Decimal("0"), validators=[MinValueValidator(0)])
    # The units it is usually bought and used in (FR-STK-4, 0.11.4): brass bar
    # counted by the inch, bought by the pack and used by the inch. Blank: the
    # stock unit. Each must convert to the stock unit.
    purchase_unit = models.CharField(
        "bought in",
        max_length=12,
        choices=units.UNIT_CHOICES,
        blank=True,
        help_text="Purchase order lines drafted from the restock list are in this unit.",
    )
    usage_unit = models.CharField(
        "used in",
        max_length=12,
        choices=units.UNIT_CHOICES,
        blank=True,
        help_text="Recording it used on a work order starts in this unit.",
    )
    markup = PercentField(
        "markup (%)",
        null=True,
        blank=True,
        help_text="Leave blank to use the default markup on materials.",
    )
    # One piece as it's bought (0.11.4): a sheet, a stick, a board, in one unit.
    # Counted in sheets or each, width × length converts it to an area (sheet
    # goods priced by area, as the laser estimator works) and a length alone to a
    # length (a 36 in stick). The thickness picks the K-factor for flat patterns.
    # The thickness has its own unit: 3 mm acrylic comes in 24 × 18 in sheets.
    thickness = models.DecimalField(max_digits=12, decimal_places=6, null=True, blank=True)
    thickness_unit = models.CharField(max_length=12, blank=True, choices=LENGTH_UNITS)
    width = models.DecimalField(max_digits=12, decimal_places=6, null=True, blank=True)
    length = models.DecimalField(max_digits=12, decimal_places=6, null=True, blank=True)
    dimension_unit = models.CharField(
        "width and length in", max_length=12, blank=True, choices=LENGTH_UNITS
    )
    #: What it weighs for its size (0.12.1): with its thickness, a blank's
    #: weight, and an area or length priced for a material bought by weight.
    density = models.DecimalField(
        max_digits=12, decimal_places=6, null=True, blank=True, help_text=DENSITY_HINT
    )
    density_unit = models.CharField(
        max_length=8, blank=True, choices=DENSITY_CHOICES, default="lb_in3"
    )
    # Sheet metal (0.11.2): where the neutral line sits in a bend, as a share
    # of the thickness, for laying out flat patterns of parts this thickness.
    k_factor = models.DecimalField(
        "K-factor",
        max_digits=4,
        decimal_places=3,
        null=True,
        blank=True,
        validators=[MinValueValidator(0), MaxValueValidator(1)],
        help_text="For sheet metal you bend: where the neutral line sits in a bend, as a share "
        "of the thickness (0.44 is common for mild steel, 0.33 for a tight bend, 0.5 for the "
        "middle). Flat patterns of parts this thickness use it.",
    )
    is_active = models.BooleanField(default=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["category", "name"]

    def __str__(self) -> str:
        # The thickness, unless the name already says it ("Brass strip 0.032" x 1").
        if self.thickness is None:
            return self.name
        shown = self.thickness_label
        plain = trim_decimal(self.thickness)
        if _says(self.name, shown, plain, plain.removeprefix("0")):
            return self.name
        return f"{self.name} {self.thickness_text}"

    def get_absolute_url(self) -> str:
        return reverse("shop:material", args=[self.pk])

    # -- Size (0.11.4) -------------------------------------------------------

    DIMENSIONS = ("thickness", "width", "length")

    # The sheet goods names, from before every material had a size: the laser
    # estimator and older API clients use them.
    @property
    def sheet_width(self):
        return self.width

    @sheet_width.setter
    def sheet_width(self, value):
        self.width = value

    @property
    def sheet_length(self):
        return self.length

    @sheet_length.setter
    def sheet_length(self, value):
        self.length = value

    @property
    def sheet_dimension_unit(self):
        return self.dimension_unit

    @sheet_dimension_unit.setter
    def sheet_dimension_unit(self, value):
        self.dimension_unit = value

    def dimension_label(self, value) -> str:
        return units.length_label(value, self.dimension_unit)

    @property
    def _quarters(self) -> bool:
        """Lumber whose thickness is in quarters, as it's sold (4/4, 8/4)."""
        t = self.thickness
        return (
            t is not None
            and self.category == self.Category.LUMBER
            and self.thickness_unit == "in"
            and t >= Decimal("0.5")
            and (t * 4) == (t * 4).to_integral_value()
        )

    @property
    def thickness_label(self) -> str:
        """Its thickness's number: lumber in quarters ("4/4"), inches as a
        fraction where exact ("3/16"), else the number ("0.032", "3")."""
        if self.thickness is None:
            return ""
        if self._quarters:
            return f"{int(self.thickness * 4)}/4"
        return units.length_label(self.thickness, self.thickness_unit)

    @property
    def thickness_text(self) -> str:
        """Its thickness with its unit: "1/8 in", "3 mm", "4/4"."""
        if self.thickness is None:
            return ""
        if self._quarters or not self.thickness_unit:
            return self.thickness_label
        return f"{self.thickness_label} {units.get(self.thickness_unit).label}"

    @property
    def size_label(self) -> str:
        """ "24 × 18 in, 3 mm thick", "36 in long, 0.032 in thick", "4/4"."""
        unit = units.get(self.dimension_unit).label if self.dimension_unit else ""
        w, length = self.width, self.length
        thick = self.thickness_text
        if w and length:
            core = f"{self.dimension_label(w)} × {self.dimension_label(length)} {unit}"
        elif length:
            core = f"{self.dimension_label(length)} {unit} long"
        elif w:
            core = f"{self.dimension_label(w)} {unit} wide"
        elif self._quarters:
            return thick
        else:
            return f"{thick} thick" if thick else ""
        return f"{core}, {thick} thick" if thick else core

    @property
    def unit_is_count(self) -> bool:
        return units.get(self.unit).dimension == "count"

    @property
    def thickness_mm(self) -> float | None:
        if not (self.thickness and self.thickness_unit):
            return None
        return float(units.canonical(self.thickness, self.thickness_unit))

    @property
    def density_g_cm3(self) -> Fraction | None:
        if not (self.density and self.density_unit in DENSITY_UNITS):
            return None
        return Fraction(self.density) * DENSITY_UNITS[self.density_unit][1]

    @property
    def density_label(self) -> str:
        if not self.density_g_cm3:
            return ""
        return f"{trim_decimal(self.density)} {DENSITY_UNITS[self.density_unit][0]}"

    def _grams_in(self, unit: str) -> Fraction | None:
        """What one `unit` of it weighs, in grams, from its density and size, or
        None: a volume from its density; an area with its thickness; a length
        with its width and thickness; one of its own count unit (a sheet, a
        stick) from its whole size."""
        density = self.density_g_cm3
        if density is None:
            return None
        u = units.get(unit)
        per_mm3 = density / 1000  # g/mm³
        if u.dimension == "mass":
            return u.factor
        if u.dimension == "volume":
            return u.factor * density  # ml are cm³
        thickness = (
            Fraction(units.canonical(self.thickness, self.thickness_unit))
            if self.thickness and self.thickness_unit
            else None
        )
        width = (
            Fraction(units.canonical(self.width, self.dimension_unit))
            if self.width and self.dimension_unit
            else None
        )
        if u.dimension == "area" and thickness:
            return u.factor * thickness * per_mm3
        if u.dimension == "length" and thickness and width:
            return u.factor * width * thickness * per_mm3
        if unit == self.unit and u.dimension == "count" and thickness and self.sheet_area_sq_mm:
            return Fraction(self.sheet_area_sq_mm) * thickness * per_mm3
        return None

    def _weight_route(self, unit: str) -> Fraction | None:
        """Stock units in one `unit` through what each weighs (0.12.1), when one
        side is a weight: an area of steel bought by the pound, say."""
        if "mass" not in (units.get(unit).dimension, units.get(self.unit).dimension):
            return None
        mine, theirs = self._grams_in(self.unit), self._grams_in(unit)
        if not mine or not theirs:
            return None
        return theirs / mine

    def weight_of(self, value, unit: str, to: str = "lb") -> Decimal | None:
        """What `value` `unit` of it weighs, in `to`, or None when its density
        and size can't say."""
        grams = self._grams_in(unit)
        if grams is None:
            return None
        return units.to_decimal(Fraction(Decimal(value)) * grams / units.get(to).factor)

    def _size_route(self, unit: str) -> Fraction | None:
        """Stock units in one `unit` through its size, or None: counted in sheets
        (or each), an area through width × length and a length through its
        length."""
        if units.get(self.unit).dimension != "count" or not self.dimension_unit:
            return None
        u = units.get(unit)
        if u.dimension == "area" and self.sheet_area_sq_mm:
            return u.factor / Fraction(self.sheet_area_sq_mm)
        if u.dimension == "length" and self.length:
            return u.factor / Fraction(units.canonical(self.length, self.dimension_unit))
        return None

    def clean(self):
        given = [f for f in self.DIMENSIONS if getattr(self, f) is not None]
        errors = {}
        for field in given:
            if getattr(self, field) <= 0:
                errors[field] = "Give a size more than zero, or leave it blank."
        if errors:
            raise ValidationError(errors)
        if self.thickness is None:
            self.thickness_unit = ""
        elif not self.thickness_unit:
            raise ValidationError({"thickness": "Say what unit its thickness is in."})
        if self.density is not None and self.density <= 0:
            raise ValidationError({"density": "Give a density more than zero, or leave it blank."})
        if self.density is not None and self.density_unit not in DENSITY_UNITS:
            raise ValidationError({"density_unit": "Say what unit its density is in."})
        if self.width is None and self.length is None:
            self.dimension_unit = ""
        elif not self.dimension_unit:
            raise ValidationError({"dimension_unit": "Say what unit its width and length are in."})
        if self.pk:
            self._check_size_against_conversions()
        if self.pk and not getattr(self, "_changing_unit", False):
            was = Material.objects.filter(pk=self.pk).values_list("unit", flat=True).first()
            if was and was != self.unit:
                reason = unit_locked(self)
                if reason:
                    raise ValidationError(
                        {
                            "unit": f"{reason} Use Change stock unit on its page, which "
                            "converts them, instead."
                        }
                    )
        errors = {}
        for field in ("purchase_unit", "usage_unit"):
            code = getattr(self, field)
            if not code or code == self.unit:
                continue
            try:
                self.per_stock_unit(code)
            except units.IncompatibleUnits:
                errors[field] = (
                    f"{units.get(code).label} doesn't convert to "
                    f"{units.get(self.unit).label}. Add that conversion first."
                )
        if errors:
            raise ValidationError(errors)

    def refresh_from_db(self, *args, **kwargs):
        # Reloaded: its conversions may have changed too.
        self.__dict__.pop("_conversion_cache", None)
        return super().refresh_from_db(*args, **kwargs)

    def drop_unconvertible_defaults(self) -> list[str]:
        """Clear a default unit that no longer converts (a conversion was removed).
        Returns what was cleared: "bought in", "used in"."""
        self._conversion_cache = list(self.conversions.all())
        cleared = []
        for field in ("purchase_unit", "usage_unit"):
            code = getattr(self, field)
            if not code:
                continue
            try:
                self.per_stock_unit(code)
            except units.IncompatibleUnits:
                setattr(self, field, "")
                cleared.append(str(self._meta.get_field(field).verbose_name))
        if cleared:
            Material.objects.filter(pk=self.pk).update(
                purchase_unit=self.purchase_unit, usage_unit=self.usage_unit
            )
        return cleared

    @property
    def buy_unit(self) -> str:
        """The unit it is bought in: `purchase_unit`, else the stock unit."""
        return self.purchase_unit or self.unit

    @property
    def use_unit(self) -> str:
        """The unit it is used in: `usage_unit`, else the stock unit."""
        return self.usage_unit or self.unit

    def also_in(self, quantity) -> list[str]:
        """`quantity` (in the stock unit) in the other units the shop gave it, for
        reading stock the way it is bought: "180 in" is also "5 stick", "1 pack"."""
        if quantity is None:
            return []
        out = []
        codes = [c.unit for c in self._conversions()]
        for code in dict.fromkeys([self.purchase_unit, self.usage_unit, *codes]):
            if not code or code == self.unit or units.get(code).dimension == "time":
                continue
            try:
                value = self.convert(quantity, self.unit, code)
            except units.IncompatibleUnits:
                continue
            shown = trim_decimal(value.quantize(Decimal("0.01")))
            out.append(f"{shown} {units.get(code).label}")
        return out[:3]

    @property
    def sheet_area_sq_mm(self) -> Decimal | None:
        """The area of one piece (a sheet), width × length."""
        if not (self.width and self.length and self.dimension_unit):
            return None
        w = units.canonical(self.width, self.dimension_unit)
        h = units.canonical(self.length, self.dimension_unit)
        return w * h

    def _check_size_against_conversions(self) -> None:
        """A conversion the shop gave wins over its size; refuse a size that says
        otherwise ("1 each = 30 in" with a 36 in length), so the two can't differ."""
        for row in self.conversions.all():
            through_size = self._size_route(row.unit)
            if through_size is None:
                continue
            given = Fraction(row.stock_quantity) / Fraction(row.quantity)
            if given != through_size:
                field = "length" if units.get(row.unit).dimension == "length" else "width"
                raise ValidationError(
                    {
                        field: f"This size doesn't match its conversion “{row}”. Change or "
                        "remove the conversion first, or leave the size out."
                    }
                )

    # -- Conversions (FR-STK-4) ----------------------------------------------
    #
    # `unit` is the stock unit: what the cost is per, and what stock is counted
    # in. Other units convert to it within a dimension, through the material's
    # own conversions ("1 box = 100 each", "1000 g = 1 spool", "1 linear ft =
    # 0.5 board ft"), or through its size (a sheet's area, a stick's length).

    def _conversions(self) -> list[MaterialUnit]:
        cache = getattr(self, "_prefetched_objects_cache", {})
        if "conversions" in cache:
            return list(cache["conversions"])
        if self.pk is None:
            return []
        if not hasattr(self, "_conversion_cache"):
            self._conversion_cache = list(self.conversions.all())
        return self._conversion_cache

    def _per_stock(self, unit: str) -> Fraction:
        """Stock units in one `unit`, exactly. Raises IncompatibleUnits."""
        u = units.get(unit)
        if units.compatible(unit, self.unit):
            return u.factor / units.get(self.unit).factor
        # A conversion the shop gave first, then its size.
        for c in self._conversions():
            if units.compatible(unit, c.unit):
                return (
                    u.factor
                    / units.get(c.unit).factor
                    * Fraction(c.stock_quantity)
                    / Fraction(c.quantity)
                )
        through_size = self._size_route(unit)
        if through_size is not None:
            return through_size
        through_weight = self._weight_route(unit)
        if through_weight is not None:
            return through_weight
        raise units.IncompatibleUnits(
            f"{self} is counted in {units.get(self.unit).label}; "
            f"there is no conversion from {u.label}."
        )

    def per_stock_unit(self, unit: str) -> Decimal:
        """How many stock units one `unit` is. Raises IncompatibleUnits."""
        return units.to_decimal(self._per_stock(unit))

    def convert(self, value, from_unit: str, to_unit: str) -> Decimal:
        """`value` in `from_unit` expressed in `to_unit`, through the stock unit if needed."""
        if units.compatible(from_unit, to_unit):
            return units.convert(value, from_unit, to_unit)
        ratio = self._per_stock(from_unit) / self._per_stock(to_unit)
        return units.to_decimal(Fraction(Decimal(value)) * ratio)

    def to_stock(self, value, unit: str) -> Decimal:
        return self.convert(value, unit, self.unit)

    def convertible_units(self) -> list[str]:
        """Unit codes a quantity of this material can be entered in."""
        out = []
        for code in units.UNITS:
            if units.get(code).dimension == "time":
                continue
            try:
                self.per_stock_unit(code)
            except units.IncompatibleUnits:
                continue
            out.append(code)
        return out

    def unit_choices(self) -> list[tuple[str, str]]:
        return [(c, units.get(c).label) for c in self.convertible_units()]

    def cost_per(self, unit: str) -> Decimal:
        """Cost of one `unit` of this material, unrounded.

        Converts within a dimension, from a per-sheet cost to an area cost when
        the sheet size is known, and through the material's own conversions.
        Raises IncompatibleUnits otherwise.
        """
        try:
            return self.unit_cost * self.per_stock_unit(unit)
        except units.IncompatibleUnits:
            raise units.IncompatibleUnits(
                f"{self} is priced per {units.get(self.unit).label}; "
                f"cannot price it per {units.get(unit).label}."
            ) from None

    def effective_markup(self, rates) -> Decimal:
        return self.markup if self.markup is not None else rates.default_material_markup


POSITIVE = MinValueValidator(Decimal("0.0001"))


class MaterialUnit(models.Model):
    """`quantity unit` of this material is `stock_quantity` of its stock unit.

    "100 each = 1 box", "1000 g = 1 spool", "1 linear ft = 0.5 board ft". One
    row covers a whole dimension: a spool given in grams also converts from kg.
    """

    id = models.UUIDField(primary_key=True, default=uuid7, editable=False)
    material = models.ForeignKey(Material, on_delete=models.CASCADE, related_name="conversions")
    quantity = models.DecimalField(
        max_digits=14, decimal_places=4, default=Decimal("1"), validators=[POSITIVE]
    )
    unit = models.CharField(max_length=12, choices=units.UNIT_CHOICES)
    stock_quantity = models.DecimalField(
        max_digits=14, decimal_places=4, default=Decimal("1"), validators=[POSITIVE]
    )

    class Meta:
        ordering = ["unit"]
        constraints = [
            models.UniqueConstraint(fields=["material", "unit"], name="one_conversion_per_unit"),
            models.CheckConstraint(
                condition=models.Q(quantity__gt=0, stock_quantity__gt=0),
                name="conversion_positive",
            ),
        ]

    def __str__(self) -> str:
        return (
            f"{trim_decimal(self.quantity)} {units.get(self.unit).label} = "
            f"{trim_decimal(self.stock_quantity)} {units.get(self.material.unit).label}"
        )

    def clean(self):
        """Refuse a conversion the material can already make (within a dimension,
        through its sheet size, or through another row): two routes could disagree."""
        if not self.unit or self.material_id is None:
            return
        material = self.material
        material._conversion_cache = list(material.conversions.exclude(pk=self.pk))
        try:
            material.per_stock_unit(self.unit)
        except units.IncompatibleUnits:
            return
        finally:
            del material._conversion_cache
        raise ValidationError(
            {
                "unit": f"{material} already converts from {units.get(self.unit).label} "
                f"to {units.get(material.unit).label}."
            }
        )


class MaterialBarcode(models.Model):
    """A manufacturer or shop barcode, and how much of the material one scan is."""

    id = models.UUIDField(primary_key=True, default=uuid7, editable=False)
    material = models.ForeignKey(Material, on_delete=models.CASCADE, related_name="barcodes")
    code = models.CharField(max_length=64, unique=True)
    quantity = models.DecimalField(
        max_digits=14, decimal_places=4, default=Decimal("1"), validators=[POSITIVE]
    )
    unit = models.CharField(max_length=12, choices=units.UNIT_CHOICES, blank=True)

    class Meta:
        ordering = ["code"]

    def __str__(self) -> str:
        return self.code

    def save(self, *args, **kwargs):
        self.code = self.code.strip()
        if not self.unit:
            self.unit = self.material.unit
        super().save(*args, **kwargs)

    def clean(self):
        self.code = self.code.strip()
        if self.unit:
            try:
                self.material.per_stock_unit(self.unit)
            except units.IncompatibleUnits as exc:
                raise ValidationError({"unit": str(exc)}) from None

"""Change stock unit (FR-STK-4, 0.11.4): count a material in another unit.

A material's stock unit is what its cost is per and what everything kept in it is
counted in: its conversions, and whatever modules hold (stock on hand and its
ledger, restock levels, plans with a blank unit). Editing the unit alone would
misread all of them, so the material form refuses it once any exist
(`models.unit_locked`), and this converts them instead, in one transaction.

The person says how the units relate ("1 each = 36 in"). Units of one dimension
(ft and in) relate on their own. Through an existing conversion the relation is
offered (`suggested`).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from fractions import Fraction

from django.core.exceptions import ValidationError
from django.db import transaction

from trammel.core import audit, units
from trammel.core.money import trim_decimal

from . import hooks
from .models import Material, MaterialUnit

PLACES = Decimal("0.0001")


@dataclass(frozen=True)
class Change:
    material: Material
    old_unit: str
    new_unit: str
    #: `old_quantity` of the old unit is `new_quantity` of the new one.
    old_quantity: Decimal
    new_quantity: Decimal
    user: object = None

    @property
    def ratio(self) -> Fraction:
        """New units in one old unit, exactly."""
        return Fraction(self.new_quantity) / Fraction(self.old_quantity)

    def to_new(self, value) -> Decimal:
        """A quantity in the old unit, in the new one, to four places."""
        return units.to_decimal(Fraction(Decimal(value)) * self.ratio).quantize(PLACES)

    def cost_to_new(self, value) -> Decimal:
        """A cost per old unit, per new unit, to four places."""
        return units.to_decimal(Fraction(Decimal(value)) / self.ratio).quantize(PLACES)

    @property
    def label(self) -> str:
        return (
            f"{trim_decimal(self.old_quantity)} {units.get(self.old_unit).label} = "
            f"{trim_decimal(self.new_quantity)} {units.get(self.new_unit).label}"
        )


def choices(material: Material) -> list[tuple[str, list[tuple[str, str]]]]:
    """Units it could be counted in instead: any but its own, and not time."""
    return [
        (dim, [(code, label) for code, label in group if code != material.unit])
        for dim, group in units.UNIT_CHOICES
        if dim != "Time"
    ]


def suggested(material: Material, new_unit: str) -> tuple[Decimal, Decimal] | None:
    """How the old unit relates to `new_unit`, if that is known already: the same
    dimension, or a conversion the material has. (1, 36) for each → in."""
    try:
        per = material.convert(Decimal(1), material.unit, new_unit)
    except units.IncompatibleUnits:
        return None
    exact = per.quantize(PLACES)
    if exact == per and exact > 0:
        return Decimal(1), exact
    # 1 in is 0.02777… each: say it the other way round, 36 in = 1 each.
    back = material.convert(Decimal(1), new_unit, material.unit)
    if back.quantize(PLACES) == back:
        return back, Decimal(1)
    return Decimal(1), exact


def _quantity(value, name: str) -> Decimal:
    try:
        value = Decimal(str(value))
    except InvalidOperation, TypeError, ValueError:
        raise ValidationError({name: "Enter a number."}) from None
    if not value.is_finite() or value <= 0:
        raise ValidationError({name: "Enter a number more than zero."})
    if value.quantize(PLACES) != value:
        raise ValidationError({name: "Use at most four decimal places."})
    return value


def _rewrite_conversions(change: Change) -> None:
    """Each conversion said in the old unit, said in the new one. One the new unit
    makes needless (36 in = 1 each, once counted in inches) goes; the old unit
    gets one if nothing else converts it ("1 each = 36 in")."""
    material = change.material
    for row in list(MaterialUnit.objects.filter(material=material)):
        if units.compatible(row.unit, change.new_unit):
            row.delete()
            continue
        stock = Fraction(row.stock_quantity) * change.ratio
        as_is = units.to_decimal(stock)
        if as_is.quantize(PLACES) == as_is:
            row.stock_quantity = as_is
        else:
            # Exactly, by scaling both sides: 1 box = 100 each becomes 36 box = 100 in.
            row.quantity = row.quantity * change.old_quantity
            row.stock_quantity = row.stock_quantity * change.new_quantity
        row.save()
    material._conversion_cache = list(MaterialUnit.objects.filter(material=material))
    try:
        through = material._per_stock(change.old_unit)
    except units.IncompatibleUnits:
        through = None
    if through is not None:
        # Its size relates them already (a 36 in stick, counted in sticks again).
        if through != change.ratio:
            old, new = units.get(change.old_unit).label, units.get(change.new_unit).label
            if through >= 1:
                says = f"1 {old} = {trim_decimal(units.to_decimal(through).quantize(PLACES))} {new}"
            else:
                back = units.to_decimal(1 / through).quantize(PLACES)
                says = f"1 {new} = {trim_decimal(back)} {old}"
            raise ValidationError(
                {"new_quantity": f"Its size says {says}. Use that, or change its size first."}
            )
    else:
        a, b = change.old_quantity, change.new_quantity
        if a != 1 and (b / a).quantize(PLACES) == b / a:
            a, b = Decimal(1), b / a
        MaterialUnit.objects.create(
            material=material, unit=change.old_unit, quantity=a, stock_quantity=b
        )
        material._conversion_cache = list(MaterialUnit.objects.filter(material=material))


@transaction.atomic
def change_stock_unit(
    material: Material,
    new_unit: str,
    *,
    old_quantity=None,
    new_quantity=None,
    user=None,
) -> Change:
    """Count `material` in `new_unit` from now on, converting everything counted
    in its old unit. `old_quantity` of the old unit is `new_quantity` of the new
    one; both may be left out when that is known (`suggested`)."""
    material = Material.objects.select_for_update().get(pk=material.pk)
    old_unit = material.unit
    try:
        target = units.get(new_unit)
    except units.IncompatibleUnits:
        raise ValidationError({"unit": "Pick a unit."}) from None
    if new_unit == old_unit:
        raise ValidationError({"unit": f"{material.name} is already counted in {target.label}."})
    if target.dimension == "time":
        raise ValidationError({"unit": "A material isn't counted in time."})
    known = suggested(material, new_unit)
    if units.compatible(old_unit, new_unit):
        old_quantity, new_quantity = known  # inches and feet relate on their own
    elif old_quantity in (None, "") or new_quantity in (None, ""):
        if known is None:
            raise ValidationError(
                {
                    "new_quantity": f"Say how much {target.label} one "
                    f"{units.get(old_unit).label} of {material.name} is."
                }
            )
        old_quantity, new_quantity = known
    change = Change(
        material=material,
        old_unit=old_unit,
        new_unit=new_unit,
        old_quantity=_quantity(old_quantity, "old_quantity"),
        new_quantity=_quantity(new_quantity, "new_quantity"),
        user=user,
    )
    hooks.unit_changed(change)
    # Counted in the new unit before its conversions are checked against it.
    material.unit = new_unit
    _rewrite_conversions(change)
    material.unit_cost = change.cost_to_new(material.unit_cost)
    for field in ("purchase_unit", "usage_unit"):
        if getattr(material, field) == new_unit:
            setattr(material, field, "")
    material._changing_unit = True
    material.full_clean()
    material.save()
    audit.record(
        "material.stock_unit",
        material,
        summary=f"{material}: counted in {target.label} from now on ({change.label})",
    )
    return change

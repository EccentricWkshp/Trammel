from __future__ import annotations

from decimal import Decimal
from uuid import UUID

from ninja import ModelSchema, Router, Schema, Status
from pydantic import Field

from trammel.api.types import choices
from trammel.core import access, audit
from trammel.core.services import save_audited

from .models import Machine, Material, Vendor

router = Router(tags=["machines and materials"])


class MachineOut(ModelSchema):
    class Meta:
        model = Machine
        fields = [
            "id",
            "name",
            "kind",
            "group",
            "runs_unattended",
            "hourly_rate",
            "is_active",
            "notes",
        ]


class MachineIn(Schema):
    name: str
    kind: choices(Machine.Kind) = Machine.Kind.OTHER
    #: Machines in the same group can stand in for each other on the schedule.
    group: str = ""
    #: Once started, runs on its own past closing (a 3D printer overnight).
    runs_unattended: bool = False
    hourly_rate: Decimal = Decimal("0")
    is_active: bool = True
    notes: str = ""


class VendorOut(ModelSchema):
    class Meta:
        model = Vendor
        fields = [
            "id",
            "name",
            "contact_name",
            "email",
            "phone",
            "website",
            "account_number",
            "payment_terms",
            "lead_time_days",
            "address",
            "is_active",
            "notes",
        ]


class VendorIn(Schema):
    name: str
    contact_name: str = ""
    email: str = ""
    phone: str = ""
    website: str = ""
    account_number: str = ""
    payment_terms: str = ""
    lead_time_days: int | None = None
    address: str = ""
    is_active: bool = True
    notes: str = ""


class MaterialConversionIn(Schema):
    """`quantity` of `unit` is `stock_quantity` of the material's stock unit:
    "1 stick = 36 in" on brass counted in inches."""

    unit: str
    quantity: Decimal = Field(default=Decimal("1"), gt=0)
    stock_quantity: Decimal = Field(gt=0)


class MaterialConversionOut(Schema):
    """`quantity` of `unit` is `stock_quantity` of the material's stock unit."""

    unit: str
    quantity: Decimal
    stock_quantity: Decimal


class MaterialOut(ModelSchema):
    #: Null without permission to see material costs: costs and margins,
    #: managing materials or managing stock (0.12.0).
    unit_cost: Decimal | None = None
    conversions: list[MaterialConversionOut] = []
    #: Before 0.11.4 only sheet goods had a size: `width`, `length` and
    #: `dimension_unit` under these names. Kept for older clients.
    sheet_width: Decimal | None = None
    sheet_length: Decimal | None = None
    sheet_dimension_unit: str = ""

    class Meta:
        model = Material
        fields = [
            "id",
            "name",
            "category",
            "sku",
            "vendor",
            "url",
            "unit",
            "purchase_unit",
            "usage_unit",
            "markup",
            "thickness",
            "thickness_unit",
            "width",
            "length",
            "dimension_unit",
            "density",
            "density_unit",
            "k_factor",
            "is_active",
            "notes",
        ]

    @staticmethod
    def resolve_unit_cost(obj, context):
        return obj.unit_cost if access.sees_material_costs(context) else None

    @staticmethod
    def resolve_sheet_width(obj):
        return obj.width

    @staticmethod
    def resolve_sheet_length(obj):
        return obj.length

    @staticmethod
    def resolve_sheet_dimension_unit(obj):
        return obj.dimension_unit

    @staticmethod
    def resolve_conversions(obj):
        return [
            {"unit": c.unit, "quantity": c.quantity, "stock_quantity": c.stock_quantity}
            for c in obj.conversions.all()
        ]


class MaterialIn(Schema):
    name: str
    category: Material.Category = Material.Category.OTHER
    sku: str = ""
    vendor_id: UUID | None = None
    #: `vendor`, as materials are listed, taken for `vendor_id` when that isn't
    #: sent (0.12.0), so what's read can be sent back.
    vendor: UUID | None = None
    url: str = ""
    unit: str = "each"
    #: Left out or null on an update, the cost it had (0.12.0): a key that can't
    #: see costs reads it as null, and sending that back mustn't zero it. On a
    #: new material, 0.
    unit_cost: Decimal | None = None
    markup: Decimal | None = None
    #: One piece as it's bought (0.11.4). Each may be a number or text as the
    #: shop writes it ("1/8", "1-1/2 in", "3 mm"). The thickness is in the unit
    #: written with it, else `thickness_unit`, else `dimension_unit`, else the
    #: shop's. Width and length share `dimension_unit`: a unit written with
    #: them is used when it's left out, and converted to it otherwise. On an
    #: update, a unit left out is the one the material had.
    thickness: Decimal | str | None = None
    thickness_unit: str = ""
    width: Decimal | str | None = None
    length: Decimal | str | None = None
    dimension_unit: str = ""
    #: The names `width`, `length` and `dimension_unit` had before 0.11.4,
    #: still taken when the new ones aren't sent.
    sheet_width: Decimal | None = None
    sheet_length: Decimal | None = None
    sheet_dimension_unit: str = ""
    #: What it weighs for its size (0.12.1), in `density_unit`: lb_in3, g_cm3,
    #: lb_ft3 or kg_m3. Left out on an update, kept.
    density: Decimal | None = Field(default=None, gt=0)
    density_unit: str = "lb_in3"
    #: Sheet metal: where the neutral line sits in a bend (0 to 1), for flat
    #: patterns of parts this thickness (0.11.2). Left out, it's kept.
    k_factor: Decimal | None = Field(default=None, ge=0, le=1)
    is_active: bool = True
    notes: str = ""
    #: The units it is usually bought and used in; blank for the stock unit. Each
    #: must convert to the stock unit. Left out, they're kept (0.11.4).
    purchase_unit: str = ""
    usage_unit: str = ""
    #: Its conversions to other units, all of them: what's sent replaces what it
    #: had. Left out, they're kept (0.11.4).
    conversions: list[MaterialConversionIn] | None = None


class StockUnitIn(Schema):
    """Count a material in another unit (0.11.4): `old_quantity` of its stock unit
    is `new_quantity` of `unit`. Both may be left out for units of one dimension
    (ft and in), or when a conversion already says it."""

    unit: str
    old_quantity: Decimal | None = Field(default=None, gt=0)
    new_quantity: Decimal | None = Field(default=None, gt=0)


#: One permission per kind covers adding, editing, archiving and deleting it.
PERMS = {
    Machine: "shop.manage_machines",
    Material: "shop.manage_materials",
    Vendor: "shop.manage_vendors",
}


def _upsert(request, model, pk, payload):
    data = payload.dict()
    # Set after the material itself: the default units must convert, which may
    # take the conversions sent with them.
    later = {
        field: data.pop(field)
        for field in LATER
        if field in data and (pk is None or field in payload.model_fields_set)
    }
    for field in LATER:
        data.pop(field, None)
    if pk is None:
        access.require(request.actor, PERMS[model])
        if model is Material:
            data = _vendor(data, payload.model_fields_set)
            data = _size(data, payload.model_fields_set)
            if data.get("unit_cost") is None:
                data["unit_cost"] = Decimal("0")
        obj = save_audited(model(**data))
    else:
        obj = access.get_or_404(request.actor, PERMS[model], model.objects.all(), pk=pk)
        if model is Material:
            data = _vendor(data, payload.model_fields_set)
            data = _size(data, payload.model_fields_set, obj)
        before = audit.snapshot(obj)
        for field, value in data.items():
            # Added since: an older client that doesn't send it keeps it as it was.
            if field in KEEP_UNLESS_SENT and field not in payload.model_fields_set:
                continue
            if field in KEEP_UNLESS_GIVEN and value is None:
                continue
            setattr(obj, field, value)
        obj = save_audited(obj, before=before)
    if later:
        _set_units(obj, later)
    return obj


def _vendor(data: dict, sent: set) -> dict:
    """`vendor` (as listed) for `vendor_id` when that isn't sent (0.12.0)."""
    vendor = data.pop("vendor", None)
    if "vendor" in sent and "vendor_id" not in sent:
        data["vendor_id"] = vendor
        sent.add("vendor_id")
    return data


#: The names before 0.11.4, and what they're called now.
OLD_SIZE_NAMES = {
    "sheet_width": "width",
    "sheet_length": "length",
    "sheet_dimension_unit": "dimension_unit",
}


def _size(data: dict, sent: set, current: Material | None = None) -> dict:
    """A material's size from the API: old names taken when the new aren't
    sent, and text read as the shop writes it (0.11.4). Updating, units not
    sent are the ones it had."""
    from .models import read_size

    for old, new in OLD_SIZE_NAMES.items():
        value = data.pop(old, None)
        if old in sent and new not in sent:
            data[new] = value
    raw = {f: data.get(f) for f in Material.DIMENSIONS}
    unit = data.get("dimension_unit") or ""
    thickness_unit = data.get("thickness_unit") or ""
    if current is not None:
        if not ({"dimension_unit", "sheet_dimension_unit"} & sent):
            unit = current.dimension_unit
        if "thickness_unit" not in sent:
            thickness_unit = current.thickness_unit
    values, unit, thickness_unit = read_size(raw, unit, thickness_unit)
    data.update(values)
    data["dimension_unit"] = unit
    data["thickness_unit"] = thickness_unit
    return data


def _set_units(material: Material, later: dict) -> None:
    """A material's conversions and default units, from the API (0.11.4)."""
    from django.core.exceptions import ValidationError
    from django.db import transaction

    from .models import MaterialUnit

    with transaction.atomic():
        replaced = later.get("conversions") is not None
        if replaced:
            wanted = later["conversions"]
            if len({c["unit"] for c in wanted}) != len(wanted):
                raise ValidationError({"conversions": ["Give each unit once."]})
            MaterialUnit.objects.filter(material=material).delete()
            for c in wanted:
                row = MaterialUnit(material=material, **c)
                try:
                    row.full_clean()
                except ValidationError as exc:
                    raise ValidationError({"conversions": exc.messages}) from None
                row.save()
            audit.record(
                "material.conversion",
                material,
                summary=f"{material}: conversions set to "
                + (", ".join(str(r) for r in material.conversions.all()) or "none"),
            )
        material._conversion_cache = list(material.conversions.all())
        sent = {f: later[f] for f in ("purchase_unit", "usage_unit") if f in later}
        if any(getattr(material, f) != v for f, v in sent.items()):
            before = audit.snapshot(material)
            for field, value in sent.items():
                setattr(material, field, value)
            save_audited(material, before=before)
        elif replaced:
            # A default unit whose conversion went is cleared, as on the page.
            material.drop_unconvertible_defaults()


#: Fields added after the API was in use (0.11.2: a material's K-factor).
KEEP_UNLESS_SENT = {"k_factor", "vendor_id", "density", "density_unit"}
#: Kept on an update when left out or sent as null (0.12.0).
KEEP_UNLESS_GIVEN = {"unit_cost"}
#: Material fields set once it is saved, and kept unless sent (0.11.4).
LATER = ("conversions", "purchase_unit", "usage_unit")


@router.get("/machines", response=list[MachineOut])
def list_machines(request):
    return access.scoped(request.actor, "shop.view", Machine.objects.all())


@router.post("/machines", response={201: MachineOut})
def create_machine(request, payload: MachineIn):
    return Status(201, _upsert(request, Machine, None, payload))


@router.put("/machines/{machine_id}", response=MachineOut)
def update_machine(request, machine_id: UUID, payload: MachineIn):
    return _upsert(request, Machine, machine_id, payload)


@router.get("/vendors", response=list[VendorOut])
def list_vendors(request):
    return access.scoped(request.actor, "shop.view", Vendor.objects.all())


@router.post("/vendors", response={201: VendorOut})
def create_vendor(request, payload: VendorIn):
    return Status(201, _upsert(request, Vendor, None, payload))


@router.put("/vendors/{vendor_id}", response=VendorOut)
def update_vendor(request, vendor_id: UUID, payload: VendorIn):
    return _upsert(request, Vendor, vendor_id, payload)


@router.get("/materials", response=list[MaterialOut])
def list_materials(request):
    return access.scoped(request.actor, "shop.view", Material.objects.all())


@router.post("/materials", response={201: MaterialOut})
def create_material(request, payload: MaterialIn):
    return Status(201, _upsert(request, Material, None, payload))


@router.put("/materials/{material_id}", response=MaterialOut)
def update_material(request, material_id: UUID, payload: MaterialIn):
    return _upsert(request, Material, material_id, payload)


@router.post("/materials/{material_id}/stock-unit", response=MaterialOut)
def change_stock_unit(request, material_id: UUID, payload: StockUnitIn):
    """Count a material in another unit, converting its cost, conversions, stock
    on hand, ledger and restock levels (0.11.4). Its stock unit can't be changed
    with PUT once anything is counted in it."""
    from . import hooks
    from .stock_unit import change_stock_unit as change

    material = access.get_or_404(
        request.actor, PERMS[Material], Material.objects.all(), pk=material_id
    )
    for perm in sorted(hooks.unit_change_permissions(material)):
        access.require(request.actor, perm)
    change(
        material,
        payload.unit,
        old_quantity=payload.old_quantity,
        new_quantity=payload.new_quantity,
        user=request.actor.user,
    )
    return Material.objects.get(pk=material.pk)

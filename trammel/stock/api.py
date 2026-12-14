"""Stock API: what is where, the ledger, and the same actions as the web pages."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from uuid import UUID

from django.core.exceptions import ValidationError
from django.http import Http404
from django.shortcuts import get_object_or_404
from ninja import Router, Schema, Status
from pydantic import Field

from trammel.core import access
from trammel.shop.models import Material, Vendor

from . import services
from .models import Location, StockLot, StockMove

router = Router(tags=["stock"])


class LocationOut(Schema):
    id: UUID
    name: str
    path: str
    parent: UUID | None
    is_active: bool

    @staticmethod
    def resolve_parent(obj):
        return obj.parent_id


class ItemOut(Schema):
    material: UUID
    name: str
    unit: str
    tracked: bool
    on_hand: Decimal
    min_quantity: Decimal | None
    reorder_quantity: Decimal | None
    default_location: UUID | None

    @staticmethod
    def resolve_material(obj):
        return obj.material_id

    @staticmethod
    def resolve_name(obj):
        return str(obj.material)

    @staticmethod
    def resolve_unit(obj):
        return obj.material.unit

    @staticmethod
    def resolve_default_location(obj):
        return obj.default_location_id


class LotOut(Schema):
    id: UUID
    number: str
    material: UUID
    location: UUID
    location_path: str
    received_on: dt.date
    qty_on_hand: Decimal
    unit: str

    @staticmethod
    def resolve_material(obj):
        return obj.item.material_id

    @staticmethod
    def resolve_location(obj):
        return obj.location_id

    @staticmethod
    def resolve_location_path(obj):
        return obj.location.path

    @staticmethod
    def resolve_unit(obj):
        return obj.item.material.unit


class MoveOut(Schema):
    id: UUID
    created_at: dt.datetime
    lot: str
    material: UUID
    location: UUID
    reason: str
    quantity: Decimal
    #: The stock unit `quantity` is in: the material's at the time (0.11.4).
    unit: str = ""
    note: str

    @staticmethod
    def resolve_lot(obj):
        return obj.lot.number

    @staticmethod
    def resolve_unit(obj):
        return getattr(obj, "stock_unit", "")

    @staticmethod
    def resolve_material(obj):
        return obj.item.material_id

    @staticmethod
    def resolve_location(obj):
        return obj.location_id


class ReceiveIn(Schema):
    material: UUID
    quantity: Decimal
    unit: str = ""
    location: UUID | None = None
    unit_cost: Decimal | None = None
    total_cost: Decimal | None = None
    received_on: dt.date | None = None
    vendor: UUID | None = None
    note: str = ""
    opening: bool = False
    update_cost: bool = True


class CountIn(Schema):
    material: UUID
    location: UUID
    counted: Decimal
    unit: str = ""
    #: What the counter was shown; the count is refused if stock has changed since.
    expected: Decimal | None = None
    note: str = ""


class TrackingIn(Schema):
    """A material's stock settings, as on its page (0.12.4). Left out, a
    setting keeps what it had; a material not yet set up starts tracked."""

    tracked: bool = True
    #: Restock when this much is left, and how much to buy: in its stock unit.
    min_quantity: Decimal | None = Field(default=None, ge=0)
    reorder_quantity: Decimal | None = Field(default=None, ge=0)
    #: Where new stock goes unless a receipt says otherwise.
    default_location: UUID | None = None


class LocationIn(Schema):
    name: str
    parent: UUID | None = None
    notes: str = ""


class LotActionIn(Schema):
    quantity: Decimal
    unit: str = ""
    to: UUID | None = None
    note: str = ""


def _view(request):
    access.require(request.actor, "stock.view")


def _material(request, pk) -> Material:
    return access.get_or_404(request.actor, "shop.view", Material.objects.all(), pk=pk)


def _location(pk) -> Location | None:
    return get_object_or_404(Location, pk=pk) if pk else None


@router.get("/locations", response=list[LocationOut])
def list_locations(request):
    _view(request)
    return Location.objects.all()


@router.post("/locations", response={201: LocationOut})
def create_location(request, payload: LocationIn):
    access.require(request.actor, "stock.manage")
    parent = _location(payload.parent)
    return Status(
        201,
        services.save_location(Location(name=payload.name, parent=parent, notes=payload.notes)),
    )


@router.get("/items", response=list[ItemOut])
def list_items(request):
    _view(request)
    return services.items_with_totals().order_by("material__name")


@router.put("/items/{material_id}", response=ItemOut)
def set_tracking(request, material_id: UUID, payload: TrackingIn):
    """Track a material in stock, or stop, with its restock levels and where
    its stock goes: what its page's stock settings do (0.12.4)."""
    access.require(request.actor, "stock.manage")
    material = _material(request, material_id)
    item = services.item_for(material)
    sent = payload.model_fields_set
    settings = {
        "tracked": payload.tracked,
        "min_quantity": payload.min_quantity,
        "reorder_quantity": payload.reorder_quantity,
        "default_location": _location(payload.default_location),
    }
    if item is not None:
        for field in settings:
            if field not in sent:
                settings[field] = getattr(item, field)
    location = settings["default_location"]
    current = item.default_location_id if item is not None else None
    if location is not None and not location.is_active and location.pk != current:
        raise ValidationError({"default_location": ["That location is archived."]})
    services.set_tracking(material, **settings)
    return services.items_with_totals().get(material=material)


@router.get("/lots", response=list[LotOut])
def list_lots(request, material: UUID | None = None, location: UUID | None = None):
    _view(request)
    qs = StockLot.objects.filter(qty_on_hand__gt=0).select_related("item__material", "location")
    if material:
        qs = qs.filter(item__material_id=material)
    if location:
        qs = qs.filter(location_id=location)
    return qs


@router.get("/moves", response=list[MoveOut])
def list_moves(request, material: UUID | None = None, limit: int = 100):
    _view(request)
    qs = StockMove.objects.select_related("lot", "item").order_by("-created_at", "-id")
    if material:
        qs = qs.filter(item__material_id=material)
    return services.with_units(qs[: max(1, min(limit, 1000))])


@router.post("/receive", response={201: LotOut})
def receive(request, payload: ReceiveIn):
    access.require(request.actor, "stock.edit")
    lot = services.receive(
        _material(request, payload.material),
        quantity=payload.quantity,
        unit=payload.unit,
        location=_location(payload.location),
        unit_cost=payload.unit_cost,
        total_cost=payload.total_cost,
        received_on=payload.received_on,
        vendor=get_object_or_404(Vendor, pk=payload.vendor) if payload.vendor else None,
        note=payload.note,
        opening=payload.opening,
        update_cost=payload.update_cost,
        user=request.actor.user,
    )
    return Status(201, lot)


@router.post("/count", response=dict)
def count(request, payload: CountIn):
    access.require(request.actor, "stock.edit")
    diff = services.count(
        _material(request, payload.material),
        location=_location(payload.location),
        counted=payload.counted,
        unit=payload.unit,
        expected=payload.expected,
        note=payload.note,
        user=request.actor.user,
    )
    return {"difference": str(diff)}


@router.post("/lots/{lot_id}/{action}", response=dict)
def lot_action(request, lot_id: UUID, action: str, payload: LotActionIn):
    access.require(request.actor, "stock.edit")
    lot = get_object_or_404(StockLot, pk=lot_id)
    if action == "transfer":
        if payload.to is None:
            from django.core.exceptions import ValidationError

            raise ValidationError("Say where it goes.")
        moved = services.transfer(
            lot,
            quantity=payload.quantity,
            unit=payload.unit,
            to=_location(payload.to),
            note=payload.note,
            user=request.actor.user,
        )
        return {"lot": str(moved.pk), "number": moved.number}
    if action == "scrap":
        services.scrap(
            lot,
            quantity=payload.quantity,
            unit=payload.unit,
            note=payload.note,
            user=request.actor.user,
        )
        return {"lot": str(lot.pk), "number": lot.number}
    raise Http404


# ---------------------------------------------------------------------------
# Bills of materials (FR-STK-6)
# ---------------------------------------------------------------------------


class BOMLineOut(Schema):
    id: UUID
    material: UUID
    material_name: str
    quantity: Decimal
    unit: str
    note: str
    position: int

    @staticmethod
    def resolve_material(obj):
        return obj.material_id

    @staticmethod
    def resolve_material_name(obj):
        return str(obj.material)


class BOMLineIn(Schema):
    material: UUID
    quantity: Decimal
    unit: str = ""
    note: str = ""
    #: The routing step that uses it, if any.
    step: UUID | None = None


def _product(request, perm, pk):
    from trammel.catalog.models import Product

    return access.get_or_404(request.actor, perm, Product.objects.all(), pk=pk)


def _bom_line(request, line_id):
    from .models import BOMLine

    line = get_object_or_404(BOMLine.objects.select_related("product"), pk=line_id)
    _product(request, "catalog.edit", line.product_id)
    return line


def _fill(line, payload: BOMLineIn):
    line.material = get_object_or_404(Material, pk=payload.material)
    line.quantity = payload.quantity
    line.unit = payload.unit or line.material.unit
    line.note = payload.note[:200]
    line.step = (
        get_object_or_404(line.product.routing_steps.all(), pk=payload.step)
        if payload.step
        else None
    )
    return line


@router.get("/products/{product_id}/bom", response=list[BOMLineOut])
def list_bom(request, product_id: UUID):
    return _product(request, "catalog.view", product_id).bom_lines.select_related("material")


@router.post("/products/{product_id}/bom", response={201: BOMLineOut})
def add_bom_line(request, product_id: UUID, payload: BOMLineIn):
    from .models import BOMLine

    product = _product(request, "catalog.edit", product_id)
    return Status(201, services.save_bom_line(_fill(BOMLine(product=product), payload)))


@router.put("/bom/{line_id}", response=BOMLineOut)
def update_bom_line(request, line_id: UUID, payload: BOMLineIn):
    return services.save_bom_line(_fill(_bom_line(request, line_id), payload))


@router.delete("/bom/{line_id}", response={204: None})
def delete_bom_line(request, line_id: UUID):
    services.delete_bom_line(_bom_line(request, line_id))
    return Status(204, None)


# ---------------------------------------------------------------------------
# What work needs from stock (0.13.0 pages; API 0.13.1)
# ---------------------------------------------------------------------------
#
# Quantities are in each material's stock unit; an area of sheet goods is a
# fraction of a sheet. Only materials tracked in stock are counted.


class WorkRef(Schema):
    """A piece of work: kind is work_order, quote_revision or rough_estimate."""

    kind: str
    id: UUID
    label: str


class RemnantOut(Schema):
    lot: UUID
    number: str
    material: UUID
    size: str
    length: Decimal | None
    width: Decimal | None
    dim_unit: str
    qty_on_hand: Decimal
    location_path: str
    #: The work order it's set aside for, if any.
    set_aside_for: str = ""

    @staticmethod
    def resolve_lot(obj):
        return obj.pk

    @staticmethod
    def resolve_material(obj):
        return obj.item.material_id

    @staticmethod
    def resolve_location_path(obj):
        return obj.location.path

    @staticmethod
    def resolve_set_aside_for(obj):
        if hasattr(obj, "set_aside_for"):  # worked out with the standing
            return obj.set_aside_for
        hold = getattr(obj, "hold", None)  # None when it has no hold
        return hold.planned.work_order.number if hold is not None else ""


class MaterialNeedOut(Schema):
    material: UUID
    name: str
    unit: str
    quantity: Decimal
    #: A remnant set aside for it, counted toward the need first.
    set_aside: Decimal


class CommittedOut(Schema):
    """Committed work in the order it gets stock: active work orders (planned
    materials not yet used) and approved quotes or change orders not yet on a
    work order."""

    work: WorkRef
    rush: bool
    needs: list[MaterialNeedOut]
    #: Materials it uses in amounts that aren't known.
    unknown: list[UUID]


class StandingOut(Schema):
    """How one material stands for one piece of work, at its place in line.
    state: covered (in stock), arriving (once what's on order comes in),
    short, or unknown (how much is needed isn't known)."""

    material: UUID
    name: str
    unit: str
    need: Decimal | None
    set_aside: Decimal
    on_hand: Decimal
    #: Needed by committed work ahead of it, and which.
    ahead: Decimal
    ahead_of_it: list[WorkRef]
    on_order: Decimal
    expected: dt.date | None
    state: str
    short: Decimal
    #: Work behind it this would leave short (a rush quote going ahead).
    takes_from: list[WorkRef]
    #: Also on other sent quotes and open rough estimates: shown, not subtracted.
    quoted: Decimal
    quoted_on: list[WorkRef]
    #: Free remnants of it, smallest first.
    remnants: list[RemnantOut]


class LineNeedOut(Schema):
    material: UUID
    #: In the stock unit; null when it isn't known or can't be converted.
    quantity: Decimal | None
    #: As the line says it.
    said_quantity: Decimal | None
    said_unit: str
    state: str


class LineCheckOut(Schema):
    line: UUID
    description: str
    needs: list[LineNeedOut]


class StockCheckOut(Schema):
    #: The worst state of its materials; "" when it uses nothing tracked in stock.
    state: str
    short: bool
    lines: list[LineCheckOut]
    materials: list[StandingOut]


class PlannedCheckOut(Schema):
    planned: UUID
    description: str
    standing: StandingOut | None


class ShortfallOut(Schema):
    material: UUID
    name: str
    unit: str
    #: By all committed work.
    needed: Decimal
    on_hand: Decimal
    on_order: Decimal
    expected: dt.date | None
    #: Beyond what's on hand and on order.
    short: Decimal
    #: The work left short, first in line first.
    work: list[WorkRef]


class HoldOut(Schema):
    id: UUID
    lot: UUID
    lot_number: str
    size: str
    qty_on_hand: Decimal
    planned: UUID
    work_order: UUID
    work_order_number: str
    created_at: dt.datetime

    @staticmethod
    def resolve_lot(obj):
        return obj.lot_id

    @staticmethod
    def resolve_lot_number(obj):
        return obj.lot.number

    @staticmethod
    def resolve_size(obj):
        return obj.lot.size

    @staticmethod
    def resolve_qty_on_hand(obj):
        return obj.lot.qty_on_hand

    @staticmethod
    def resolve_planned(obj):
        return obj.planned_id

    @staticmethod
    def resolve_work_order(obj):
        return obj.planned.work_order_id

    @staticmethod
    def resolve_work_order_number(obj):
        return obj.planned.work_order.number


class HoldIn(Schema):
    #: The work order's planned material it's for.
    planned: UUID
    #: A remnant of that material, on hand.
    lot: UUID


def _refs(work) -> list[dict]:
    return [{"kind": w.kind, "id": w.id, "label": w.label} for w in work if w is not None]


def _remnant(lot, for_wo: str):
    lot.set_aside_for = for_wo
    return lot


def _standing(s) -> dict:
    m = s.material
    return {
        "material": m.pk,
        "name": str(m),
        "unit": m.unit,
        "need": s.need,
        "set_aside": s.held,
        "on_hand": s.on_hand,
        "ahead": s.ahead,
        "ahead_of_it": _refs(s.ahead_work),
        "on_order": s.on_order,
        "expected": s.expected,
        "state": s.state,
        "short": s.short,
        "takes_from": _refs(s.takes_from_work),
        "quoted": s.quoted,
        "quoted_on": _refs(s.quoted_work),
        "remnants": [_remnant(lot, who) for lot, who in s.remnants],
    }


def _check(lines, check) -> dict:
    from . import obligations

    if check is None:
        return {"state": "", "short": False, "lines": [], "materials": []}
    out_lines = []
    for line in lines:
        needs = [
            {
                "material": n.material_id,
                "quantity": n.quantity,
                "said_quantity": n.said[0],
                "said_unit": n.said[1],
                "state": (
                    obligations.UNKNOWN
                    if n.quantity is None
                    else check.standings[n.material_id].state
                ),
            }
            for n in check.lines.get(line.pk, [])
            if n.material_id in check.standings
        ]
        if needs:
            out_lines.append({"line": line.pk, "description": line.description, "needs": needs})
    return {
        "state": check.worst,
        "short": bool(check.short),
        "lines": out_lines,
        "materials": [_standing(s) for s in check.standings.values()],
    }


@router.get("/committed", response=list[CommittedOut])
def committed_work(request):
    """Committed work in the order it gets stock: the schedule's queue order
    (priority, then promised and due dates, then moves made in the queue)."""
    from . import obligations

    _view(request)
    claims = obligations.committed()
    ids = {m for c in claims for m in (*c.needs, *c.unknown)}
    materials = {str(m.pk): m for m in Material.objects.filter(pk__in=ids)}
    out = []
    for claim in claims:
        if not claim.needs and not claim.unknown:
            continue
        out.append(
            {
                "work": _refs([claim.ref])[0],
                "rush": claim.rush,
                "needs": [
                    {
                        "material": m,
                        "name": str(materials[m]),
                        "unit": materials[m].unit,
                        "quantity": qty,
                        "set_aside": claim.held.get(m, obligations.ZERO),
                    }
                    for m, qty in sorted(claim.needs.items())
                ],
                "unknown": sorted(claim.unknown),
            }
        )
    return out


@router.get("/short", response=list[ShortfallOut])
def short_for_work(request):
    """Tracked materials committed work needs more of than is on hand and on
    order: the restock list's Short for committed work."""
    from . import obligations

    _view(request)
    return [
        {
            "material": f.material.pk,
            "name": str(f.material),
            "unit": f.material.unit,
            "needed": f.needed,
            "on_hand": f.on_hand,
            "on_order": f.on_order,
            "expected": f.expected,
            "short": f.short,
            "work": _refs(f.work),
        }
        for f in obligations.shortfalls()
    ]


@router.get("/check/quote-revisions/{revision_id}", response=StockCheckOut)
def check_quote_revision(request, revision_id: UUID):
    """Whether a quote revision's materials are in stock, as its page shows
    them: not being committed, it's placed after committed work of its priority
    or higher (rush first, as is a quote with a rush fee line)."""
    from trammel.quotes.models import QuoteRevision

    from . import obligations

    _view(request)
    revision = access.get_or_404(
        request.actor,
        "quotes.view",
        QuoteRevision.objects.select_related("quote__job"),
        pk=revision_id,
    )
    return _check(*obligations.check_revision(revision))


@router.get("/check/rough-estimates/{rough_id}", response=StockCheckOut)
def check_rough_estimate(request, rough_id: UUID):
    from trammel.quotes.models import RoughEstimate

    from . import obligations

    _view(request)
    rough = access.get_or_404(
        request.actor, "quotes.view_rough_estimates", RoughEstimate.objects.all(), pk=rough_id
    )
    return _check(*obligations.check_rough(rough))


@router.get("/check/work-orders/{wo_id}", response=list[PlannedCheckOut])
def check_work_order(request, wo_id: UUID):
    """A work order's planned materials at its place in line; empty once it's
    no longer active. A planned material not tracked in stock has no standing."""
    from trammel.workorders.models import WorkOrder

    from . import obligations

    _view(request)
    wo = access.get_or_404(request.actor, "workorders.view", WorkOrder.objects.all(), pk=wo_id)
    found = obligations.check_work_order(wo)
    planned = wo.planned_materials.in_bulk(list(found))
    return [
        {
            "planned": pk,
            "description": planned[pk].description,
            "standing": _standing(s) if s is not None else None,
        }
        for pk, s in found.items()
    ]


def _planned(request, pk, perm):
    from trammel.workorders.models import PlannedMaterial

    planned = get_object_or_404(
        PlannedMaterial.objects.select_related("work_order__job", "material"), pk=pk
    )
    access.require(request.actor, perm, planned.work_order)
    return planned


@router.get("/planned/{planned_id}/remnants", response=list[RemnantOut])
def planned_remnants(
    request,
    planned_id: UUID,
    length: Decimal | None = None,
    width: Decimal | None = None,
    unit: str = "in",
):
    """Remnants of a planned material's material, at least `length` × `width`
    either way round, smallest first: the ones to choose from to set aside."""
    _view(request)
    planned = _planned(request, planned_id, "workorders.view")
    if planned.material_id is None:
        return []
    if unit not in services.AREA_OF:
        raise ValidationError({"unit": ["Not a unit of length."]})
    found = services.remnants(planned.material, length=length, width=width, unit=unit)
    return found.select_related("hold__planned__work_order")[:200]


@router.get("/holds", response=list[HoldOut])
def list_holds(request, work_order: UUID | None = None):
    """Remnants set aside for work orders' planned materials."""
    from .models import RemnantHold

    _view(request)
    qs = RemnantHold.objects.select_related("lot", "planned__work_order").order_by("created_at")
    if work_order:
        qs = qs.filter(planned__work_order_id=work_order)
    return qs


@router.post("/holds", response={201: HoldOut})
def hold_remnant(request, payload: HoldIn):
    """Set a remnant aside for a planned material: it counts toward that need
    first and isn't available to other work."""
    access.require(request.actor, "stock.edit")
    planned = _planned(request, payload.planned, "workorders.edit")
    lot = get_object_or_404(StockLot, pk=payload.lot)
    hold = services.hold_remnant(planned, lot, user=request.actor.user)
    return Status(201, hold)


@router.delete("/holds/{hold_id}", response={204: None})
def release_hold(request, hold_id: UUID):
    from .models import RemnantHold

    access.require(request.actor, "stock.edit")
    hold = get_object_or_404(
        RemnantHold.objects.select_related("planned__work_order", "lot"), pk=hold_id
    )
    access.require(request.actor, "workorders.edit", hold.planned.work_order)
    services.release_hold(hold)
    return Status(204, None)

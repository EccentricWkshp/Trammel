"""How stock plugs into materials, work orders, the home screen and search."""

from __future__ import annotations

import re

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models.signals import post_save
from django.urls import reverse
from django.utils.http import urlencode

from trammel.catalog import costing
from trammel.core import (
    access,
    archive,
    dashboard,
    modules,
    panels,
    report_cards,
    scan,
    search,
    units,
)
from trammel.quotes import hooks as quote_hooks
from trammel.shop import hooks as shop_hooks
from trammel.shop.models import Material, MaterialBarcode
from trammel.workorders import hooks as wo_hooks

from . import hooks, obligations, services
from .floor import LENGTH_UNITS
from .models import Location, StockItem, StockLot, StockMove

# The stock list shows every material, so it is where the materials menu leads, and a
# material is added with its stock details.
shop_hooks.materials_home_is("stock:list", "stock")
shop_hooks.material_form_is("stock:add", "stock")
# Stock is counted in the stock unit: it can't simply be edited, and Change stock
# unit converts lots, their ledger and restock levels (0.11.4).
shop_hooks.unit_lock(services.unit_lock)
shop_hooks.on_unit_change(services.convert_stock)


@scan.record
def open_scanned(request, pk):
    """A label's link opens the lot, location or material on the shop floor."""
    actor = request.actor
    if access.has_perm(actor, "stock.view"):
        if StockLot.objects.filter(pk=pk).exists():
            return reverse("stock:floor_lot", args=[pk])
        if Location.objects.filter(pk=pk).exists():
            return reverse("stock:floor_location", args=[pk])
    if access.has_perm(actor, "shop.view") and Material.objects.filter(pk=pk).exists():
        return reverse("stock:floor_material", args=[pk])
    return None


@scan.text
def find_scanned(request, code):
    """A lot number, or a barcode on the material's packaging."""
    actor = request.actor
    if access.has_perm(actor, "stock.view"):
        lot = StockLot.objects.filter(number__iexact=code).first()
        if lot:
            return reverse("stock:floor_lot", args=[lot.pk])
    if access.has_perm(actor, "shop.view"):
        found = MaterialBarcode.objects.filter(code=code).first()
        if found:
            return reverse("stock:floor_material", args=[found.material_id])
    return None


BARCODE = re.compile(r"[0-9A-Za-z.\-]{4,64}")


@scan.unknown
def offer_new_material(request, code):
    """A barcode nobody knows yet: offer to add the material it belongs to."""
    if BARCODE.fullmatch(code) and access.has_perm(request.actor, "shop.manage_materials"):
        return (
            f"{reverse('stock:add')}?{urlencode({'barcode': code})}",
            f"No material has the barcode {code} yet. Add it here.",
        )
    return None


@wo_hooks.carry_over
def plan_bill_of_materials(wo, line, operation, steps=None):
    services.plan_bom(wo, line, operation, steps)


@costing.part
def materials(product):
    """A product's bill of materials at current material costs."""
    lines, total = services.bom_cost(product)
    if not lines:
        return []
    return [costing.Part("Materials", total, f"{len(lines)} on the bill of materials")]


def _material_saved(sender, instance, created, **kwargs):
    """A material edited by hand: products using it are costed again."""
    from trammel.core import modules

    if not created and modules.is_enabled("stock"):
        services.refresh_costs_using(instance)


post_save.connect(_material_saved, sender=Material, dispatch_uid="stock.material_cost")


@wo_hooks.planned_use
def planned_use_mode():
    from .models import StockSettings

    return StockSettings.load().planned_use


@wo_hooks.operation_done
def record_planned_when_done(operation, user):
    """In automatic mode, an operation marked done records what was planned for it."""
    from trammel.workorders import services as wos

    from .models import StockSettings

    if StockSettings.load().planned_use != StockSettings.PlannedUse.AUTO:
        return
    ready = [p for p in wos.ready_to_record(operation.work_order) if p.operation_id == operation.pk]
    if not ready:
        return
    # If stock is short, the operation is still done: the materials wait on the work
    # order's prompt instead.
    try:
        with transaction.atomic():
            wos.use_planned(operation.work_order, ready, user=user)
    except ValidationError, units.IncompatibleUnits:
        pass


@wo_hooks.material_handler
def draw_tracked_material(
    wo,
    *,
    material,
    quantity,
    unit,
    description,
    unit_cost,
    note,
    billable,
    lot,
    user,
    leftover=None,
):
    """Tracked materials come out of stock at lot cost; returns go back to their lots."""
    if services.tracked_item(material) is None:
        return None
    if unit_cost is not None:
        raise ValidationError(
            f"{material} is tracked in stock, so its cost comes from the lots used. "
            "Leave the cost blank."
        )
    if quantity < 0:
        if leftover:
            raise ValidationError("A return has no leftover piece.")
        return services.return_to_stock(
            wo, material, quantity=-quantity, unit=unit, note=note, billable=billable, user=user
        )
    return services.consume(
        wo,
        material,
        quantity=quantity,
        unit=unit,
        lot=lot,
        leftover=leftover,
        description=description,
        note=note,
        billable=billable,
        user=user,
    )


@wo_hooks.planned_note
def planned_in_stock(planned):
    """“120 g in stock: Rack A / Shelf 1” beside each planned material that is
    tracked; and, while the work order is active, how it stands at its place
    in line (0.13.0): what work ahead of it needs, and whether it's short."""
    notes = _where_in_stock(planned)
    planned = [p for p in planned if p.pk in notes]
    if not planned:
        return notes
    standings = obligations.check_work_order(planned[0].work_order)
    held = _held_for(planned)
    for p in planned:
        text, level = notes[p.pk], ""
        if p.pk in held:
            lot = held[p.pk]
            text += f"; set aside: remnant {lot.number} ({lot.size}), {lot.location.path}"
        standing = standings.get(p.pk)
        if standing is not None and p.used_at is None:
            words, level = _standing_words(standing)
            text += words
        notes[p.pk] = (text, level)
    return notes


def _standing_words(s) -> tuple[str, str]:
    """“; 2 sheet for work ahead (WO-00012); short 0.4 sheet”, and its level."""
    text = ""
    if s.ahead > 0:
        labels = ", ".join(s.ahead_labels[:3]) + ("…" if len(s.ahead_labels) > 3 else "")
        text += f"; {show(s.ahead, s.material)} for work ahead of it ({labels})"
    expected = f" by {format_date(s.expected)}" if s.expected else ""
    if s.state == obligations.SHORT:
        on_order = f", even with {show(s.on_order, s.material)} on order" if s.on_order else ""
        return f"{text}; short {show(s.short, s.material)}{on_order}", "short"
    if s.state == obligations.ARRIVING:
        return f"{text}; covered once what's on order arrives{expected}", "warn"
    if s.state == obligations.UNKNOWN:
        return f"{text}; how much is needed isn't known", "warn"
    return text, ""


def show(value, material) -> str:
    """A quantity for reading: to three places, in the material's stock unit."""
    from decimal import ROUND_HALF_UP, Decimal

    return services.fmt(value.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP), material.unit)


def format_date(value) -> str:
    from trammel.core.templatetags.trammel import d

    return d(value)


def _held_for(planned) -> dict:
    """{planned pk: remnant lot} set aside, still there."""
    return held_remnants([p.pk for p in planned])


@wo_hooks.held
def held_remnants(planned_ids) -> dict:
    from .models import RemnantHold

    holds = RemnantHold.objects.filter(
        planned_id__in=list(planned_ids), lot__qty_on_hand__gt=0
    ).select_related("lot__location", "lot__hold")
    return {h.planned_id: h.lot for h in holds}


@wo_hooks.planned_actions
def remnant_and_order_actions(request, wo, planned):
    """Set aside a remnant for a planned material, record from it or release
    it; order what the work order is short of (0.13.0)."""
    if not wo.is_active or not access.has_perm(request.actor, "stock.edit"):
        return None
    ids = {p.material_id for p in planned if p.material_id and p.used_at is None}
    tracked = set(
        services.StockItem.objects.filter(material_id__in=ids, tracked=True).values_list(
            "material_id", flat=True
        )
    )
    free = set(
        StockLot.objects.filter(
            item__material_id__in=tracked,
            qty_on_hand__gt=0,
            length__isnull=False,
            hold__isnull=True,
        ).values_list("item__material_id", flat=True)
    )
    held = _held_for(planned)
    out = wo_hooks.PlannedActions()
    for p in planned:
        if p.used_at is not None or p.material_id not in tracked:
            continue
        actions = []
        if p.pk in held:
            lot = held[p.pk]
            actions.append(
                wo_hooks.Action(
                    f"Record from {lot.number}",
                    f"{wo.get_absolute_url()}?tab=materials&use={p.pk}#record-material",
                )
            )
            actions.append(
                wo_hooks.Action(
                    f"Release {lot.number}", reverse("stock:hold_release", args=[lot.hold.pk]), True
                )
            )
        elif p.material_id in free:
            actions.append(
                wo_hooks.Action("Set aside a remnant…", reverse("stock:hold_pick", args=[p.pk]))
            )
        if actions:
            out.rows[p.pk] = actions
    if obligations.work_order_shortfall(wo):
        out.page = [
            wo_hooks.Action(label, url, True)
            for label, url in hooks.shortfall_actions(request.actor, wo)
        ]
    return out


@quote_hooks.stock_check
def quote_stock(request, *, lines, revision=None, rough=None):
    """Under each line, what it needs and whether it's in stock; below them, each
    material: needed, on hand, needed by work ahead, on order (0.13.0)."""
    if not access.has_perm(request.actor, "stock.view"):
        return None
    rush = any(line.kind == "rush" and line.included for line in lines if hasattr(line, "included"))
    check = obligations.check_document(lines, revision=revision, rough=rough, rush=rush)
    if check is None:
        return None
    out = quote_hooks.StockCheck(template="stock/_obligations.html", level=check.worst)
    for line in lines:
        notes = []
        for need in check.lines.get(line.pk, []):
            s = check.standings.get(need.material_id)
            if s is None:
                continue
            if need.quantity is None:
                notes.append(
                    quote_hooks.StockNote(
                        f"Uses {s.material}: how much isn't known, so it can't be checked "
                        "against stock.",
                        "warn",
                    )
                )
                continue
            notes.append(quote_hooks.StockNote(*_line_words(need.quantity, s)))
        out.notes[line.pk] = notes
    for s in check.standings.values():
        out.rows.append(_summary_row(s))
        if s.state == obligations.SHORT:
            out.short.append(f"{s.material} (short {show(s.short, s.material)})")
    return out


def _line_words(quantity, s) -> tuple[str, str]:
    needs = f"Needs {show(quantity, s.material)} of {s.material}"
    if s.state == obligations.SHORT:
        return f"{needs}: not enough in stock or on order (see Stock).", "short"
    if s.state == obligations.ARRIVING:
        when = f", expected {format_date(s.expected)}" if s.expected else ""
        return f"{needs}: in stock once what's on order arrives{when}.", "warn"
    if s.takes_from:
        return (
            f"{needs}: in stock if this goes ahead of {', '.join(s.takes_from)}, "
            f"which would then be short.",
            "warn",
        )
    return f"{needs}: in stock.", ""


def _summary_row(s) -> dict:
    m = s.material
    result = {
        obligations.COVERED: "In stock",
        obligations.ARRIVING: "Once what's on order arrives",
        obligations.SHORT: f"Short {show(s.short, m)}",
        obligations.UNKNOWN: "Amount not known",
    }[s.state]
    notes = []
    if s.takes_from:
        notes.append(f"Rush: goes ahead of {', '.join(s.takes_from)}, which would then be short.")
    if s.remnants:
        sizes = ", ".join(f"{lot.size} ({lot.number})" for lot, _ in s.remnants[:4])
        more = f" and {len(s.remnants) - 4} more" if len(s.remnants) > 4 else ""
        notes.append(f"Remnants: {sizes}{more}.")
    if s.quoted:
        labels = ", ".join(s.quoted_labels[:3]) + ("…" if len(s.quoted_labels) > 3 else "")
        notes.append(f"Also on {labels}: {show(s.quoted, m)}, not counted until approved.")
    return {
        "material": m,
        "url": m.stock.get_absolute_url(),
        "need": show(s.need, m) if s.need is not None else "?",
        "on_hand": show(s.on_hand, m),
        "ahead": show(s.ahead, m) if s.ahead else "",
        "ahead_labels": ", ".join(s.ahead_labels[:3]) + ("…" if len(s.ahead_labels) > 3 else ""),
        "on_order": show(s.on_order, m) if s.on_order else "",
        "expected": s.expected,
        "state": s.state,
        "result": result,
        "notes": notes,
    }


def _where_in_stock(planned):
    """“120 g in stock: Rack A / Shelf 1” for each planned material that is tracked."""
    ids = {p.material_id for p in planned if p.material_id}
    if not ids:
        return {}
    where: dict = {}
    lots = (
        StockLot.objects.filter(item__material_id__in=ids, item__tracked=True, qty_on_hand__gt=0)
        .select_related("item__material", "location")
        .order_by("received_on", "created_at")
    )
    pieces: dict = {}
    for lot in lots:
        if lot.is_remnant:
            pieces.setdefault(lot.item.material_id, []).append(lot.size)
            continue
        entry = where.setdefault(lot.item.material_id, [services.ZERO, [], lot.item.material])
        entry[0] += lot.qty_on_hand
        if lot.location.path not in entry[1]:
            entry[1].append(lot.location.path)
    tracked = set(
        services.StockItem.objects.filter(material_id__in=ids, tracked=True).values_list(
            "material_id", flat=True
        )
    )
    notes = {}
    for p in planned:
        if p.material_id not in tracked:
            continue
        extra = ""
        if p.material_id in pieces:
            sizes = pieces[p.material_id]
            extra = f"; remnant{'s' if len(sizes) > 1 else ''} {', '.join(sizes[:4])}"
            extra += "…" if len(sizes) > 4 else ""
        if p.material_id not in where:
            notes[p.pk] = f"None in stock{extra}"
            continue
        qty, places, material = where[p.material_id]
        notes[p.pk] = f"{services.fmt(qty, material.unit)} in stock: {', '.join(places)}{extra}"
    return notes


@panels.register("shop.material")
def material_stock(request, material):
    if not access.has_perm(request.actor, "stock.view"):
        return None
    from .forms import CountForm, LotActionForm, ReceiveForm, TrackingForm

    item = services.item_for(material)
    can_edit = access.has_perm(request.actor, "stock.edit")
    can_manage = access.has_perm(request.actor, "stock.manage")
    tracked = item is not None and item.tracked
    lots = list(item.lots.filter(qty_on_hand__gt=0).select_related("location")) if item else []
    # Remnants first: an offcut that fits is used before a new sheet is cut.
    lots.sort(key=lambda x: (not x.is_remnant, x.received_on, x.created_at))
    context = {
        "material": material,
        "item": item,
        "tracked": tracked,
        "lots": lots,
        "on_hand": sum((x.qty_on_hand for x in lots), services.ZERO),
        "value": sum((x.value_on_hand for x in lots), services.ZERO),
        "low": tracked
        and item.min_quantity is not None
        and sum((x.qty_on_hand for x in lots), services.ZERO) <= item.min_quantity,
        "moves": services.with_units(
            StockMove.objects.filter(item=item)
            .select_related("lot", "location", "user")
            .order_by("-created_at", "-id")[:25]
        )
        if item
        else [],
        "can_edit": can_edit and tracked,
        "can_manage": can_manage,
        "can_costs": access.sees_stock_costs(request.actor),
        "unit_label": material.get_unit_display(),
        # 180 in is also 5 stick and 1 pack: read the way it's bought (0.11.4).
        "also": material.also_in(sum((x.qty_on_hand for x in lots), services.ZERO)) if lots else [],
    }
    if can_manage:
        context["tracking_form"] = TrackingForm(instance=item, material=material)
    if can_edit and tracked:
        context["receive_form"] = ReceiveForm(material=material, item=item)
        context["count_form"] = CountForm(material=material, item=item)
        context["lot_form"] = LotActionForm(material=material)
        context["locations"] = Location.objects.filter(is_active=True)
        context["length_units"] = LENGTH_UNITS
        here = {}
        for x in lots:
            if not x.is_remnant:
                here[x.location] = here.get(x.location, services.ZERO) + x.qty_on_hand
        context["by_location"] = sorted(here.items(), key=lambda kv: kv[0].path)
    return panels.Panel(
        "Stock",
        "stock/_material_panel.html",
        context,
        order=10,
        tab="stock",
        count=len(lots) or None,
    )


@dashboard.register(
    "stock.low",
    "Low stock",
    order=45,
    permission="stock.view",
    description="Tracked materials at or below their restock level.",
)
def low_stock(request):
    qs = services.restock_list()
    rows = list(qs[: dashboard.LIMIT])
    return dashboard.Section(
        template="stock/_home_low.html",
        rows=rows,
        total=qs.count() if len(rows) == dashboard.LIMIT else None,
        more_url=reverse("stock:restock"),
        empty="Nothing needs restocking.",
    )


@dashboard.register(
    "stock.short",
    "Short for work",
    order=46,
    permission="stock.view",
    description="Tracked materials that work orders and approved quotes need more of than "
    "is on hand and on order, in the schedule's order (0.13.0).",
)
def short_for_work(request):
    rows = obligations.shortfalls()
    return dashboard.Section(
        template="stock/_home_short.html",
        rows=rows[: dashboard.LIMIT],
        total=len(rows) if len(rows) > dashboard.LIMIT else None,
        more_url=reverse("stock:restock") + "#short-heading",
        empty="Committed work has what it needs.",
    )


@search.register("Stock lots")
def lots(actor, term):
    if not (modules.is_enabled("stock") and access.has_perm(actor, "stock.view")):
        return
    for lot in StockLot.objects.filter(number__icontains=term.strip()).select_related(
        "item__material", "location"
    )[:10]:
        yield search.Hit(
            "Stock lot",
            f"{lot.number} {lot.item.material}",
            lot.get_absolute_url(),
            str(lot.location),
        )


@search.register("Stock locations")
def locations(actor, term):
    if not (modules.is_enabled("stock") and access.has_perm(actor, "stock.view")):
        return
    qs = search.matching(Location.objects.all(), term, ("name", "path"), ("notes",))
    for loc in qs.order_by("path")[:10]:
        yield search.Hit(
            "Stock location",
            loc.path,
            loc.get_absolute_url(),
            "" if loc.is_active else "archived",
        )


for title, description, url_name, order in (
    (
        "Stock valuation",
        "What stock is on hand and worth, on any date, by material, category or location.",
        "stock:valuation",
        10,
    ),
    (
        "Stock adjustments",
        "Stock found, counted, scrapped or taken back out, and what it was worth.",
        "stock:adjustments",
        11,
    ),
    ("Stock history", "Every change to stock: received, used, moved, counted.", "stock:moves", 12),
    ("Restock list", "What is at or below its restock level.", "stock:restock", 13),
    ("Remnants", "Offcuts kept in stock, their size, age and value.", "stock:remnants", 14),
):
    report_cards.register(title, description, url_name, permission="stock.view", order=order)


@archive.on_delete("shop.material")
def drop_unused_stock_record(material):
    """A material going to the trash takes its stock settings with it. Nothing
    has been stocked (or it couldn't be deleted), so no history is lost."""
    StockItem.objects.filter(material=material).delete()


@panels.register("catalog.product")
def bill_of_materials(request, product):
    """What goes into one of the product (FR-STK-6)."""
    if not access.has_perm(request.actor, "catalog.view"):
        return None
    from trammel.shop.models import Material as M

    lines, cost = services.bom_cost(product)
    can_edit = access.has_perm(request.actor, "catalog.edit")
    editing = request.GET.get("edit", "") if can_edit else ""
    return panels.Panel(
        "Bill of materials",
        "stock/_bom_panel.html",
        {
            "product": product,
            "lines": lines,
            "cost": cost,
            "steps": list(product.routing_steps.all()),
            "editing": next((line for line in lines if str(line.pk) == editing), None),
            "can_edit": can_edit,
            "can_costs": access.has_perm(request.actor, "core.see_costs"),
            "materials": M.objects.filter(is_active=True).order_by("name"),
            "units": [c for c, _ in units.UNITS.items() if units.get(c).dimension != "time"],
        },
        order=10,
        tab="bom",
        count=len(lines) or None,
    )

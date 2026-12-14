"""How purchasing plugs into stock, work orders, materials and the home screen."""

from __future__ import annotations

from django.db.models import F
from django.urls import reverse
from django.utils import timezone

from trammel.core import access, agenda, dashboard, modules, panels, report_cards, search
from trammel.stock import hooks as stock_hooks

from . import services
from .models import POLine, PurchaseOrder, Status, VendorItem


@stock_hooks.on_order
def on_order(item_ids):
    return services.on_order(item_ids)


@stock_hooks.arriving
def expected_dates(item_ids):
    return services.expected(item_ids)


@stock_hooks.shortfall_action
def order_shortfall(actor, wo):
    """Order what's short (0.13.0): draft orders for what a work order is short of."""
    if not access.has_perm(actor, "purchasing.create"):
        return None
    return "Order what's short", reverse("purchasing:for_work_order", args=[wo.pk])


stock_hooks.restock_action("Create purchase orders", "purchasing:from_restock")


@panels.register("workorders.workorder")
def work_order_purchases(request, wo):
    """What has been bought for this work order, and whether it has arrived (FR-PUR-4)."""
    if not access.has_perm(request.actor, "purchasing.view"):
        return None
    lines = list(
        POLine.objects.filter(work_order=wo, order__deleted_at=None)
        .exclude(order__status=Status.CANCELLED)
        .select_related("order__vendor")
        .order_by("order__created_at", "position")
    )
    if not lines:
        return None
    for line in lines:
        line.state = services.line_status(line)
    waiting = [x for x in lines if x.state != "all"]
    return panels.Panel(
        "Purchases",
        "purchasing/_work_order_panel.html",
        {"lines": lines, "waiting": waiting},
        order=40,
        tab="purchases",
        count=len(waiting) or None,
    )


@panels.register("shop.material")
def material_vendors(request, material):
    """Who the material is bought from, their SKU and the last price."""
    if not access.has_perm(request.actor, "purchasing.view"):
        return None
    items = list(VendorItem.objects.filter(material=material).select_related("vendor"))
    open_lines = list(
        POLine.objects.filter(
            material=material, order__status=Status.ORDERED, order__deleted_at=None
        ).select_related("order__vendor")
    )
    if not items and not open_lines:
        return None
    for line in open_lines:
        line.state = services.line_status(line)
    return panels.Panel(
        "Purchasing",
        "purchasing/_material_panel.html",
        {
            "items": items,
            "open_lines": open_lines,
            "can_costs": access.sees_material_costs(request.actor),
        },
        order=20,
    )


@dashboard.register(
    "purchasing.expected",
    "Deliveries expected",
    order=48,
    permission="purchasing.view",
    description="Purchase orders placed and not yet received, the late ones first.",
)
def expected(request):
    qs = (
        PurchaseOrder.objects.filter(status=Status.ORDERED)
        .select_related("vendor")
        .order_by(F("expected_on").asc(nulls_last=True), "ordered_on")
    )
    rows = list(qs[: dashboard.LIMIT])
    today = timezone.localdate()
    for po in rows:
        po.late = po.expected_on is not None and po.expected_on < today
        po.state = services.receipt_state(po)
    return dashboard.Section(
        template="purchasing/_home_expected.html",
        rows=rows,
        total=qs.count() if len(rows) == dashboard.LIMIT else None,
        more_url=reverse("purchasing:list"),
        empty="Nothing on order.",
    )


@agenda.register(permission="purchasing.view")
def deliveries(request, start, end):
    """Placed orders not yet all here, on the day they are expected."""
    today = timezone.localdate()
    out = []
    for po in PurchaseOrder.objects.filter(
        status=Status.ORDERED, expected_on__range=(start, end)
    ).select_related("vendor"):
        if services.receipt_state(po) == "all":
            continue
        out.append(
            agenda.Entry(
                day=po.expected_on,
                # Not “Delivery”: that is a job's delivery date.
                label="Arriving",
                text=f"{po.number} {po.vendor}",
                url=po.get_absolute_url(),
                late=po.expected_on < today,
                kind="delivery",
            )
        )
    return out


@search.register("Purchase orders")
def purchase_orders(actor, term):
    if not (modules.is_enabled("purchasing") and access.has_perm(actor, "purchasing.view")):
        return
    qs = search.matching(
        PurchaseOrder.objects.select_related("vendor"),
        term,
        ("number", "vendor_reference", "vendor__name"),
        ("notes",),
    )
    for po in qs.order_by("-created_at")[:10]:
        yield search.Hit(
            "Purchase order",
            f"{po.number or 'Draft'} {po.vendor}",
            po.get_absolute_url(),
            po.get_status_display(),
        )


for title, description, url_name, order in (
    (
        "Purchasing spend",
        "Orders placed, by vendor, month or material: goods, tax and shipping.",
        "purchasing:spend",
        20,
    ),
    (
        "Open orders",
        "What is on order and still to come, the late deliveries first.",
        "purchasing:open_orders",
        21,
    ),
    (
        "Price history",
        "What each item cost, from which vendor, order by order.",
        "purchasing:prices",
        22,
    ),
    (
        "Returns and cost variances",
        "Refunds for less than goods were worth, and landed cost changes for goods used.",
        "purchasing:variances",
        23,
    ),
):
    report_cards.register(title, description, url_name, permission="purchasing.view", order=order)

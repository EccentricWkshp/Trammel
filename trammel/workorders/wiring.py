from django.db.models import Case, Count, F, IntegerField, Q, Value, When
from django.urls import reverse

from trammel.core import access, dashboard, panels
from trammel.core.access import SYSTEM
from trammel.jobs import hooks
from trammel.shop import hooks as shop_hooks

from . import hooks as hooks_wo
from .models import ACTIVE, PlannedMaterial, Status, WorkOrder
from .models import Operation as _Op

OpStatus = _Op.State


@shop_hooks.on_unit_change
def _keep_planned_unit(change):
    """A planned material with no unit was planned in the stock unit: the old one.
    Say so, so a stock unit change doesn't change how much is planned (0.11.4)."""
    PlannedMaterial.objects.filter(material=change.material, unit="").exclude(quantity=None).update(
        unit=change.old_unit
    )


@panels.register("quotes.quoterevision")
def quote_production(request, revision):
    """The Production tab on a quote (0.8.2): how long its lines take, and when
    the schedule could finish the work if it were approved now."""
    from django.utils import timezone

    from trammel.quotes import production
    from trammel.quotes import services as quotes

    from . import scheduling

    if not access.has_perm(request.actor, "workorders.view"):
        return None
    job = revision.quote.job
    times = production.for_revision(revision)
    timed = [t for t in times if t.has_time]
    # Once approved, the work orders doing it are scheduled for real.
    doing = list(
        WorkOrder.objects.filter(
            Q(source_revision=revision) | Q(operations__source_revision=revision)
        )
        .exclude(status__in=[Status.CLOSED, Status.CANCELLED])
        .distinct()
    )
    plan = scheduling.build() if doing else None
    fee_line = quotes.rush_line(revision)
    # Approved with its rush fee in scope, the job becomes Rush.
    rush_quote = fee_line is not None and fee_line.included
    is_rush = rush_quote or job.priority == quotes.RUSH_PRIORITY
    forecast = rush = None
    if not doing and timed:
        forecast = scheduling.forecast(revision, rush=is_rush)
        if not is_rush and forecast and forecast.finish:
            rush = scheduling.forecast(revision, rush=True)
    promise = timezone.localtime(forecast.finish).date() if forecast and forecast.finish else None
    fee = None
    if rush and rush.finish and quotes.rush_configured(revision):
        fee = quotes.rush_amount(revision, list(revision.included_lines()))
    return panels.Panel(
        "Production",
        "workorders/_quote_production.html",
        {
            "revision": revision,
            "job": job,
            "times": timed,
            "untimed": [t.line for t in times if not t.has_time],
            "labor": sum(t.labor for t in timed),
            "run": sum(t.run for t in timed),
            "wait": sum(t.wait for t in timed),
            "doing": [(wo, plan.for_work_order(wo)) for wo in doing],
            "forecast": forecast,
            "promise": promise,
            "promise_late": scheduling.late(forecast.wo, forecast.finish) if forecast else None,
            # Only worth offering when rushing it would finish it sooner.
            "rush": rush if rush and rush.finish and rush.finish < forecast.finish else None,
            "rush_fee": fee,
            "is_rush": is_rush,
            "rush_quote": rush_quote,
            "rush_offered": fee_line is not None and fee_line.is_optional,
            "can_mark_rush": revision.is_draft
            and access.has_perm(request.actor, "quotes.edit", revision),
            "can_promise": promise is not None
            and promise != job.promised_date
            and job.status not in ("closed", "declined", "cancelled")
            and access.has_perm(request.actor, "jobs.edit", job),
        },
        tab="production",
        order=10,
    )


@hooks.check("completed")
def work_orders_complete(job):
    open_wos = job.work_orders.filter(status__in=ACTIVE)
    for wo in open_wos:
        yield f"Work order {wo.number} is {wo.get_status_display().lower()}."


@hooks.check("closed")
def work_orders_closed(job):
    for wo in job.work_orders.exclude(status__in=[Status.CLOSED, Status.CANCELLED]):
        yield f"Work order {wo.number} is not closed."


@hooks.register_outstanding
def open_work_orders(job):
    """§6.2: a forced closeout cancels open work orders and closes complete ones."""
    for wo in job.work_orders.exclude(status__in=[Status.CLOSED, Status.CANCELLED]):
        if wo.status == Status.COMPLETE:

            def close(choice, wo=wo):
                WorkOrder.objects.filter(pk=wo.pk).update(materials_confirmed=True)
                wo.refresh_from_db()
                WorkOrder.lifecycle.apply(wo, Status.CLOSED, actor=SYSTEM)

            yield hooks.Outstanding(
                key=f"work_order:{wo.pk}",
                label=f"Work order {wo.number} is complete, not closed",
                choices=[("close", "Close it")],
                resolve=close,
                detail={"work_order": wo.number, "status": wo.status},
            )
        else:

            def cancel(choice, wo=wo):
                WorkOrder.lifecycle.apply(
                    wo, Status.CANCELLED, actor=SYSTEM, reason="Job force-closed"
                )

            yield hooks.Outstanding(
                key=f"work_order:{wo.pk}",
                label=f"Work order {wo.number} is {wo.get_status_display().lower()}",
                choices=[("cancel", "Cancel it")],
                resolve=cancel,
                detail={"work_order": wo.number, "status": wo.status},
            )


@panels.register("jobs.job")
def job_work_orders(request, job):
    if not access.has_perm(request.actor, "workorders.view"):
        return None
    from trammel.quotes.models import QuoteRevision

    from .services import can_create_for

    return panels.Panel(
        "Work orders",
        "workorders/_job_panel.html",
        {
            "work_orders": access.scoped(
                request.actor, "workorders.view", job.work_orders.all()
            ).order_by("created_at"),
            "approved": QuoteRevision.objects.filter(
                quote__job=job, quote__kind="quote", status="approved"
            ).select_related("quote"),
            "can_create": access.has_perm(request.actor, "workorders.create", job),
            "create_problems": can_create_for(job),
        },
        order=20,
        tab="work-orders",
        count=job.work_orders.count(),
    )


@dashboard.register(
    "workorders.active",
    "Open work orders",
    order=40,
    permission="workorders.view",
    description="Work orders not yet complete, waiting ones first.",
)
def active_work_orders(request):
    qs = access.scoped(
        request.actor, "workorders.view", WorkOrder.objects.filter(status__in=ACTIVE)
    )
    ordered = qs.select_related("job__customer").order_by(
        Case(
            When(status=Status.WAITING, then=Value(0)),
            default=Value(1),
            output_field=IntegerField(),
        ),
        F("target_completion").asc(nulls_last=True),
        "created_at",
    )
    rows = list(ordered[: dashboard.LIMIT])
    return dashboard.Section(
        template="workorders/_home_active.html",
        rows=rows,
        total=qs.count() if len(rows) == dashboard.LIMIT else None,
        more_url=reverse("workorders:list"),
        empty="No open work orders.",
    )


@dashboard.register(
    "workorders.to_record",
    "Materials waiting to be recorded",
    order=45,
    permission="workorders.edit",
    description="Work orders with operations done whose planned materials aren't recorded yet.",
)
def materials_to_record(request):
    if hooks_wo.planned_use_mode() == "off":
        return None
    waiting = Q(
        planned_materials__used_at__isnull=True,
        planned_materials__operation__status=OpStatus.DONE,
        planned_materials__material__isnull=False,
        planned_materials__quantity__isnull=False,
    )
    qs = (
        access.scoped(request.actor, "workorders.edit", WorkOrder.objects.filter(status__in=ACTIVE))
        .annotate(waiting=Count("planned_materials", filter=waiting))
        .filter(waiting__gt=0)
    )
    rows = list(qs.select_related("job__customer").order_by("number")[: dashboard.LIMIT])
    return dashboard.Section(
        template="workorders/_home_to_record.html",
        rows=rows,
        total=qs.count() if len(rows) == dashboard.LIMIT else None,
        more_url=reverse("workorders:list"),
        empty="Every done operation's materials are recorded.",
    )


@panels.register("workorders.workorder")
def work_order_change_orders(request, wo):
    """The job's approved change orders: those on this work order, and those not
    on any yet, to add (FR-WO-5)."""
    from trammel.core import modules

    from . import services

    if not modules.is_enabled("quotes") or not access.has_perm(request.actor, "quotes.view"):
        return None
    added = services.change_orders_on(wo)
    pending = services.pending_change_orders(wo.job)
    if not added and not pending:
        return None
    return panels.Panel(
        "Change orders",
        "workorders/_change_orders.html",
        {
            "wo": wo,
            "added": added,
            "pending": pending,
            "can_add": wo.status in ACTIVE
            and access.has_perm(request.actor, "workorders.edit", wo),
        },
        order=30,
        tab="change-orders",
        count=len(added) + len(pending),
    )


def _change_order_approved(revision, approval=None):
    from trammel.core import modules

    from . import services

    if modules.is_enabled("workorders"):
        services.add_approved_change_order(revision, approval)


def _connect():
    from trammel.quotes import services as quotes

    quotes.on_approved.append(_change_order_approved)


_connect()

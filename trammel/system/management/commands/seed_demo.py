"""Fill a test instance with realistic sample data, through the real services.

Every record is created the way the application creates it — lifecycle moves,
document numbers, audit entries and all — so the result behaves exactly like a
shop that has been using Trammel for a few weeks. Never run this on real data.
"""

from __future__ import annotations

import datetime as dt
from decimal import Decimal as D

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from trammel.core import audit
from trammel.core.access import SYSTEM

MARKER = "demo.trammel.test"  # every demo customer's email domain


def at(days_ago: int, hour: int = 9, minute: int = 0) -> dt.datetime:
    day = timezone.localdate() - dt.timedelta(days=days_ago)
    return timezone.make_aware(dt.datetime.combine(day, dt.time(hour, minute)))


def _shop_clock():
    """The shop's own time zone, as its pages use: "today" and every date made
    here are the shop's, not UTC's (a US evening is already tomorrow in UTC).
    A fresh setup has chosen it; the business step sets one if not."""
    import zoneinfo

    from trammel.core.models import BusinessProfile

    name = BusinessProfile.load().timezone
    if name == "UTC":
        name = "America/Los_Angeles"
    try:
        return timezone.override(zoneinfo.ZoneInfo(name))
    except zoneinfo.ZoneInfoNotFoundError, ValueError:
        return timezone.override(dt.UTC)


def _paid_on(invoice, days_ago: int) -> dt.date:
    """`days_ago`, but never before the invoice's own date."""
    day = timezone.localdate() - dt.timedelta(days=days_ago)
    return max(day, invoice.invoice_date) if invoice.invoice_date else day


def _sketch(kind: str) -> bytes:
    """A simple line drawing as a PNG, standing in for a file a customer sends:
    a logo, a measured alcove, or a table's breadboard ends."""
    import io

    from PIL import Image, ImageDraw

    image = Image.new("RGB", (640, 420), "white")
    pen = ImageDraw.Draw(image)
    ink = (40, 44, 52)
    if kind == "logo":
        pen.ellipse((190, 40, 450, 300), outline=ink, width=8)
        pen.line((270, 100, 270, 240), fill=ink, width=14)
        pen.line((270, 100, 370, 100), fill=ink, width=14)
        pen.line((270, 165, 345, 165), fill=ink, width=14)
        pen.text((248, 330), "FOUNDRY BREWING", fill=ink, font_size=22)
        pen.text((276, 362), "est. 2019", fill=ink, font_size=18)
    elif kind == "alcove":
        pen.rectangle((220, 30, 420, 390), outline=ink, width=4)
        pen.line((180, 30, 180, 390), fill=ink, width=2)
        pen.text((60, 200), "108 in", fill=ink, font_size=22)
        pen.line((220, 405, 420, 405), fill=ink, width=2)
        pen.text((290, 380), "38 in", fill=ink, font_size=20)
        pen.rectangle((220, 360, 420, 390), outline=ink, width=2)
        pen.text((440, 365), "baseboard", fill=ink, font_size=18)
    else:
        pen.rectangle((120, 120, 520, 300), outline=ink, width=4)
        pen.rectangle((80, 120, 120, 300), outline=ink, width=4)
        pen.rectangle((520, 120, 560, 300), outline=ink, width=4)
        for y in (160, 210, 260):
            pen.line((120, y, 520, y), fill=(150, 150, 150), width=1)
        pen.text((210, 330), "breadboard ends, 3 in wide", fill=ink, font_size=22)
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


class Command(BaseCommand):
    help = "Fill a TEST instance with sample customers, jobs, quotes, work orders and invoices."

    def add_arguments(self, parser):
        parser.add_argument("--yes", action="store_true", help="Do not ask for confirmation.")
        parser.add_argument(
            "--only",
            choices=["schedule", "models", "portal", "rough_estimates"],
            help="Add just this part (to an instance that already has demo data).",
        )

    def handle(self, *args, yes=False, only=None, **options):
        from trammel.accounts.models import User
        from trammel.customers.models import Customer

        if not only and Customer.all_objects.filter(email__endswith=MARKER).exists():
            raise CommandError("Demo data is already loaded.")
        admin = User.objects.filter(is_admin=True, is_active=True).order_by("date_joined").first()
        if admin is None:
            raise CommandError("Complete the setup page first; demo data needs an admin.")
        if not yes and input("This adds sample data to THIS instance. Type DEMO: ") != "DEMO":
            raise CommandError("Cancelled.")
        with (
            audit.acting_as(admin, source="cli"),
            _shop_clock(),
            transaction.atomic(),
        ):
            builder = Builder(admin, self.stdout)
            if only:
                getattr(builder, only)()
            else:
                builder.run()
        self.stdout.write(self.style.SUCCESS("Demo data loaded."))


class Builder:
    def __init__(self, admin, out):
        self.admin = admin
        self.out = out

    def say(self, text):
        self.out.write(f"  {text}")

    # ------------------------------------------------------------------
    def run(self):
        self.business()
        self.staff()
        self.shop()
        self.stock()
        self.tax()
        self.catalog()
        self.routings()
        self.customers()
        self.jobs()
        self.routed_job()
        self.purchasing()
        self.direct_sale()
        self.schedule()
        self.models()
        self.rough_estimates()
        self.portal()

    # ------------------------------------------------------------------
    def rough_estimates(self):
        """Rough estimates (0.12.0): a walnut coffee table someone asked about, priced
        from a cut list with the woodworking estimator (0.12.3); a rough
        laser sign design from an existing customer; and one that went nowhere.
        Adds to an instance already holding demo data (``--only rough_estimates``)."""
        from trammel.customers.models import Customer
        from trammel.quotes import rough as roughs
        from trammel.quotes.estimators import ESTIMATORS
        from trammel.quotes.models import RoughEstimate
        from trammel.shop.models import Machine, Material

        if RoughEstimate.objects.filter(title="Walnut coffee table").exists():
            self.say("rough estimates already there")
            return

        def estimate(rough, key, **inputs):
            form = ESTIMATORS[key].form_class()(inputs)
            if not form.is_valid():
                raise CommandError(f"Demo rough estimate {key}: {form.errors.as_text()}")
            roughs.save_line(roughs.estimate_line(rough, key, form.cleaned_data))

        laser = Machine.objects.filter(kind="laser", is_active=True).order_by("name").first()
        walnut = Material.objects.get(name="Black walnut")
        ply = Material.objects.get(name="Baltic birch plywood")
        oil = Material.objects.get(name="Danish oil")

        table = roughs.create_rough_estimate(
            RoughEstimate(
                title="Walnut coffee table",
                asked_by="Marcus Webb",
                phone="206-555-0187",
                notes="About 48 x 24 in, 17 in high, solid walnut top and legs, simple aprons. "
                "Saw a photo of one at a friend's. Wants it before the holidays.",
            )
        )

        def part(count, length, width, thickness, name):
            return {
                "count": count,
                "name": name,
                "length": length,
                "width": width,
                "thickness": thickness,
                "material": str(walnut.pk),
            }

        estimate(
            table,
            "wood",
            description="Walnut coffee table, about 48 x 24 in",
            quantity="1",
            length_unit="in",
            parts=[
                part(1, "48", "24", "7/8", "top"),
                part(4, "16-1/8", "2-1/4", "2-1/4", "legs"),
                part(2, "40", "3-1/2", "3/4", "long aprons"),
                part(2, "16", "3-1/2", "3/4", "short aprons"),
            ],
            lumber_waste_pct="30",
            sheet_waste_pct="15",
            cutting_hours="6",
            assembly_hours="5",
            setup_hours="1.5",
            finish=str(oil.pk),
            coats="3",
            coverage="130",
            coverage_unit="sq_ft",
            finishing_hours="3",
        )

        sign = roughs.create_rough_estimate(
            RoughEstimate(
                title="Cabin sign, rough design",
                customer=Customer.objects.filter(email__endswith=MARKER).order_by("name").first(),
                notes="Sent a sketch: the cabin's name over pine trees, about 18 x 8 in. "
                "Engraved and cut out, birch ply.",
            )
        )
        if laser is not None:
            estimate(
                sign,
                "laser",
                description="Cabin sign, about 18 x 8 in",
                quantity="1",
                material=str(ply.pk),
                area="144",
                area_unit="sq_in",
                waste_pct="20",
                cut_minutes="9",
                engrave_minutes="25",
                machine=str(laser.pk),
                labor_minutes="15",
                setup_minutes="45",
            )

        shelf = roughs.create_rough_estimate(
            RoughEstimate(title="Floating shelves, three", asked_by="Dana at the market")
        )
        roughs.save_line(roughs.amount_line(shelf, "Three oak shelves, 36 in", D("420")))
        roughs.close(shelf, "too_expensive", "Found some at a big-box store.")
        self.say("3 rough estimates: a walnut table, a laser sign and one that went nowhere")

    # ------------------------------------------------------------------
    MODELS_MARK = "Floating shelf brackets"

    def models(self):
        """3D models (0.11.x): a turned tap handle prototype (STL) on the rush
        tap handle job, for the 3D viewer; and a floating-shelf bracket in
        3/16 in steel (STEP) on a job of its own with an open work order, which
        unfolds to a flat pattern that prints on its traveler, with the steel
        and SendCutSend's K-factor for it. Adds to an instance already holding
        demo data (``--only models``) as well as to a fresh one. Their previews
        and flat patterns are made by the worker, as for any upload."""
        from django.core.files.uploadedfile import SimpleUploadedFile

        from trammel.customers.models import Customer
        from trammel.files import samples, step
        from trammel.files import services as files
        from trammel.jobs.models import Job
        from trammel.quotes import services as quotes
        from trammel.shop.models import Material
        from trammel.workorders import services as wos
        from trammel.workorders.models import WorkOrder

        if Job.objects.filter(tags__contains=["models"]).exists():
            self.say("the 3D model demo was loaded")
            return
        steel, _ = Material.objects.get_or_create(
            name="Mild steel sheet, HRPO",
            defaults={
                "category": "metal",
                "thickness": D("0.187"),
                "thickness_unit": "in",
                "k_factor": D("0.36"),
                "density": D("0.284"),
                "density_unit": "lb_in3",
                "unit": "sheet",
                "unit_cost": D("96.00"),
                "width": D("48"),
                "length": D("96"),
                "dimension_unit": "in",
                "notes": "K-factor 0.36 and a 0.125 in inside bend radius: SendCutSend's "
                "rule for 0.187 in HRPO mild steel.",
            },
        )

        rush = WorkOrder.objects.filter(title=self.SCHEDULE_MARK).select_related("job").first()
        if rush is not None:
            files.upload(
                SimpleUploadedFile("tap-handle-prototype.stl", samples.turned_stl()),
                name="tap-handle-prototype.stl",
                title="Tap handle prototype",
                attach_to=rush.job,
                user=self.admin,
            )

        if not step.available():
            self.say(f"{steel} and the tap handle model (no OpenCascade: no STEP bracket)")
            return
        demo = {c.email.split("@")[0]: c for c in Customer.objects.filter(email__endswith=MARKER)}
        customer = demo.get("ava", Customer.internal())
        job = self._job(
            customer,
            self.MODELS_MARK,
            "Six steel brackets for the walnut floating shelves: 3/16 in mild steel, laser "
            "cut and bent, powder coated black.",
            due=18,
            tags=["models", "metal"],
        )
        rev = self._quote(
            job,
            [
                (
                    "adhoc",
                    {
                        "description": "Shelf bracket, 3/16 in steel, cut, bent and powder coated",
                        "quantity": "6",
                        "unit": "each",
                        "unit_price": "38",
                        "unit_cost": "14",
                    },
                )
            ],
        )
        # The approval's staff notification would only queue a test email.
        notify = [h for h in quotes.on_approved if h.__module__.endswith("notifications.wiring")]
        for hook in notify:
            quotes.on_approved.remove(hook)
        try:
            self._approve(rev, "Ava Lindqvist")
        finally:
            quotes.on_approved.extend(notify)
        files.upload(
            SimpleUploadedFile("shelf-bracket.step", samples.shelf_bracket()),
            name="shelf-bracket.step",
            title="Shelf bracket",
            attach_to=job,
            user=self.admin,
        )
        job.refresh_from_db()
        wos.create(job, title="Cut and bend six shelf brackets", revision=rev)
        self.say(f"{steel}, a tap handle model, and a sheet metal bracket job with a work order")

    # ------------------------------------------------------------------
    SCHEDULE_MARK = "Rush: 40 engraved tap handles"

    def schedule(self):
        """Open work for the shop schedule (0.8.x): jobs competing for people and
        a printer group, a rush job pinned to stay late, a weekend pin, a pin
        before its steps can be done, an operation kept on its machine, and a
        work order moved up the queue. Adds to an instance already holding
        demo data (``--only schedule``) as well as to a fresh one."""
        from trammel.core import workhours
        from trammel.core.services import save_audited
        from trammel.customers.models import Customer
        from trammel.jobs import services as jobs
        from trammel.jobs.models import Job, Priority
        from trammel.quotes import services as quotes
        from trammel.shop.models import Machine
        from trammel.workorders import services as wos
        from trammel.workorders.models import WorkOrder

        # The printers run unattended overnight (0.8.3); set even when the rest
        # of this part was loaded before.
        for name in ("Prusa MK4", "Bambu Lab X1-C"):
            for printer in Machine.objects.filter(name=name, runs_unattended=False):
                before = audit.snapshot(printer)
                printer.runs_unattended = True
                save_audited(printer, before=before)
        # Loaded before: its jobs are tagged (titles can be renamed).
        if (
            Job.objects.filter(tags__contains=["schedule"]).exists()
            or WorkOrder.objects.filter(title=self.SCHEDULE_MARK).exists()
        ):
            self.say("printers set to run unattended; the rest of the schedule demo was loaded")
            return

        def machine(name, kind, rate):
            return Machine.objects.get_or_create(
                name=name,
                defaults={
                    "kind": kind,
                    "hourly_rate": D(rate),
                    "runs_unattended": kind == "printer_3d",
                },
            )[0]

        prusa = machine("Prusa MK4", "printer_3d", "6")
        bambu = machine("Bambu Lab X1-C", "printer_3d", "8")
        laser = machine("Epilog Fusion 32", "laser", "85")
        cnc = machine("ShopBot Desktop", "cnc", "65")
        for printer in (prusa, bambu):
            if not printer.group:
                before = audit.snapshot(printer)
                printer.group = "FDM printers"
                save_audited(printer, before=before)

        demo = {c.email.split("@")[0]: c for c in Customer.objects.filter(email__endswith=MARKER)}
        internal = Customer.internal()

        def who(key):
            return demo.get(key, internal)

        hours = workhours.Hours.load()
        today = timezone.localdate()
        ahead = [today + dt.timedelta(days=k) for k in range(1, 22)]
        workdays = [d for d in ahead if hours.shift_on(d)]
        day_off = next((d for d in ahead if not hours.shift_on(d)), None)

        def approved(customer, title, scope, *, quoted_hours, **job):
            j = self._job(customer, title, scope, tags=["schedule"], **job)
            if customer.is_internal:
                jobs.transition(j, "approved", actor=self.admin)
            else:
                rev = self._quote(
                    j, [("labor", {"description": title, "quantity": str(quoted_hours)})]
                )
                self._approve(rev, customer.name)
            j.refresh_from_db()
            return j

        def work_order(job, title, *steps):
            wo = wos.create(job, title=title)
            ops = []
            for name, on, labor, run, wait, *note in steps:
                op = wos.add_operation(wo, name=name, machine=on)
                wos.update_operation(
                    op,
                    name=name,
                    description=note[0] if note else "",
                    machine=on,
                    planned_labor_minutes=D(labor) if labor else None,
                    planned_machine_minutes=D(run) if run else None,
                    planned_wait_hours=D(wait) if wait else None,
                )
                ops.append(op)
            return wo, ops

        # The approvals' staff notifications would only queue test emails.
        notify = [h for h in quotes.on_approved if h.__module__.endswith("notifications.wiring")]
        for hook in notify:
            quotes.on_approved.remove(hook)
        try:
            # A rush: pinned to the next working day, staying late to finish.
            j = approved(
                who("foundry"),
                "Rush tap handles for the festival",
                "40 walnut tap handles engraved with the festival logo, needed this week.",
                quoted_hours=5,
                due=3,
                promised=3,
                priority=Priority.RUSH,
            )
            _wo, (_setup, engrave) = work_order(
                j,
                self.SCHEDULE_MARK,
                ("Set up the engraving file", laser, 30, 0, 0),
                ("Engrave the handles", laser, 15, 240, 0),
            )
            if workdays:
                wos.pin_operation(engrave, pinned_date=workdays[0], pinned_overtime=True)

            # Printers in a group: the second job goes to whichever is free.
            j = approved(
                who("northwest"),
                "Cable organizers for the shop counter",
                "50 printed cable organizers in black PETG, packed in tens.",
                quoted_hours=9,
                due=10,
            )
            _wo, (_print, pack) = work_order(
                j,
                "Cable organizers ×50",
                ("Print the organizers", prusa, 15, 480, 0),
                ("Pack and label", None, 20, 0, 0),
            )
            # Pinned to today, before the printing can be done: flagged.
            wos.pin_operation(pack, pinned_date=today)
            j = approved(
                who("lantern"),
                "Menu holder clips",
                "Replacement clips for the table menu holders, printed in white PLA.",
                quoted_hours=4,
                due=12,
            )
            work_order(j, "Menu holder clips", ("Print the clips", prusa, 10, 240, 0))
            j = approved(
                who("ava"),
                "Phone stand",
                "A desk phone stand with a textured finish.",
                quoted_hours=3,
                due=20,
                priority=Priority.LOW,
            )
            _wo, (stand,) = work_order(
                j,
                "Phone stand",
                (
                    "Print the stand",
                    prusa,
                    10,
                    180,
                    0,
                    "Only the Prusa has the textured sheet this needs.",
                ),
            )
            wos.pin_operation(stand, machine_pinned=True)

            # A glue-up and its wait, with the finishing pinned to a day off.
            j = approved(
                who("tom"),
                "Walnut keepsake box",
                "A small walnut box with a sliding lid and an engraved monogram.",
                quoted_hours=6,
                due=8,
                promised=8,
            )
            _wo, (_mill, _glue, finish, _lid) = work_order(
                j,
                "Walnut keepsake box",
                ("Mill the box parts", cnc, 30, 90, 0),
                ("Glue up", None, 45, 0, 12),
                ("Sand and finish", None, 180, 0, 0),
                ("Engrave the lid", laser, 10, 20, 0),
            )
            if day_off:
                wos.pin_operation(
                    finish, pinned_date=day_off, pinned_from=dt.time(9), pinned_overtime=True
                )
        finally:
            quotes.on_approved.extend(notify)

        # The shop's own work, moved up the queue ahead of customer work.
        j = approved(
            internal,
            "Reorganize the lumber rack",
            "Sort the offcuts and rack them by species and thickness.",
            quoted_hours=0,
            due=30,
            priority=Priority.LOW,
        )
        rack, _ops = work_order(
            j, "Reorganize the lumber rack", ("Sort and rack the offcuts", None, 240, 0, 0)
        )
        wos.move_in_queue(rack, "up")
        wos.move_in_queue(rack, "up")
        self.say(
            "open work for the schedule: a printer group, a rush pinned to stay late, "
            "a weekend pin, a pin too early, one kept on its machine, one moved up the queue"
        )

    # ------------------------------------------------------------------
    def business(self):
        from trammel.core.models import BusinessProfile, ShopRates

        b = BusinessProfile.load()
        for field, value in {
            "phone": "(253) 555-0142",
            "email": "shop@demo.trammel.test",
            "address_line1": "1120 Pacific Ave",
            "city": "Tacoma",
            "region": "WA",
            "postal_code": "98402",
            "tax_registration_numbers": "WA UBI: 604-555-123",
        }.items():
            if not getattr(b, field):
                setattr(b, field, value)
        if b.timezone == "UTC":
            b.timezone = "America/Los_Angeles"
        b.save()
        r = ShopRates.load()
        if not r.labor_hourly_rate:
            r.labor_hourly_rate, r.labor_daily_rate = D("75"), D("540")
            r.shop_overhead_rate, r.default_material_markup = D("12"), D("35")
            r.consumables_allowance, r.minimum_job_charge = D("5"), D("50")
            r.rush_fee_kind, r.rush_fee_value, r.rush_fee_minimum = "percent", D("25"), D("50")
            r.save()
        self.say("business details and shop rates")

    def staff(self):
        from trammel.accounts.models import Role, User
        from trammel.core.modules import all_permissions

        hand, _ = Role.objects.get_or_create(
            name="Shop hand",
            defaults={
                "description": "Works jobs on the floor.",
                "permissions": [
                    "customers.view",
                    "jobs.view",
                    "quotes.view",
                    "workorders.view",
                    "workorders.edit",
                    "time.view",
                    "time.track",
                    "files.view",
                    "files.upload",
                    "shop.view",
                    "catalog.view",
                ],
            },
        )
        manager, _ = Role.objects.get_or_create(
            name="Manager",
            defaults={
                "description": "Runs the office: quotes, invoices, scheduling.",
                "permissions": [
                    p for p in all_permissions() if not p.startswith(("core.manage", "accounts."))
                ],
            },
        )
        self.hand = User.objects.filter(email="sam@demo.trammel.test").first()
        if self.hand is None:
            self.hand = User.objects.create_user(
                "sam@demo.trammel.test", None, full_name="Sam Ortiz", labor_cost_rate=D("32")
            )
            self.hand.roles.add(hand)
            office = User.objects.create_user(
                "riley@demo.trammel.test", None, full_name="Riley Chen"
            )
            office.roles.add(manager)
        self.say(
            "roles “Shop hand” and “Manager”, users Sam Ortiz and Riley Chen "
            "(no passwords; issue a password link from Users to sign in as them)"
        )

    def shop(self):
        from trammel.shop.models import Machine, Material, Vendor

        def machine(name, kind, rate, **calculator):
            return Machine.objects.get_or_create(
                name=name, defaults={"kind": kind, "hourly_rate": D(rate), **calculator}
            )[0]

        # Rate calculator inputs, so job costing shows each machine's real margin.
        self.laser = machine(
            "Epilog Fusion 32",
            "laser",
            "85",
            purchase_cost=D("38000"),
            salvage_value=D("8000"),
            lifespan_hours=15000,
            maintenance_cost=D("250"),
            maintenance_interval_hours=500,
            power_kw=D("2.5"),
            wear_parts=[
                {"name": "Laser tube / source", "cost": "4500", "life_hours": 8000},
                {"name": "Lenses and mirrors", "cost": "300", "life_hours": 1500},
            ],
            failure_pct=D("3"),
            markup_pct=D("300"),
        )
        self.printer = machine(
            "Prusa MK4",
            "printer_3d",
            "6",
            purchase_cost=D("1100"),
            lifespan_hours=6000,
            maintenance_cost=D("40"),
            maintenance_interval_hours=750,
            power_kw=D("0.12"),
            wear_parts=[{"name": "Nozzle / hotend", "cost": "35", "life_hours": 800}],
            failure_pct=D("10"),
            markup_pct=D("200"),
        )
        self.cnc = machine(
            "ShopBot Desktop",
            "cnc",
            "65",
            purchase_cost=D("14000"),
            salvage_value=D("3000"),
            lifespan_hours=12000,
            power_kw=D("3.5"),
            consumables_per_hour=D("1.50"),
            wear_parts=[{"name": "Router bits", "cost": "60", "life_hours": 40}],
            failure_pct=D("3"),
            markup_pct=D("400"),
        )
        machine("SawStop table saw", "saw", "15")
        # Metal fabrication (0.12.1): a brake and a welder.
        machine("Box and pan brake, 48 in", "brake", "35")
        machine("MIG welder", "welder", "40")

        def vendor(name, **kw):
            return Vendor.objects.get_or_create(name=name, defaults=kw)[0]

        self.edensaw = vendor(
            "Edensaw",
            contact_name="Counter sales",
            phone="(360) 555-0142",
            website="https://example.com/edensaw",
            account_number="TR-20931",
            payment_terms="Net 30",
            lead_time_days=2,
        )
        self.crosscut = vendor(
            "Crosscut Hardwoods",
            phone="(206) 555-0188",
            payment_terms="Credit card",
            lead_time_days=1,
        )
        self.filament_vendor = vendor(
            "Printed Solid", website="https://example.com/filament", lead_time_days=4
        )

        def material(name, **kw):
            return Material.objects.get_or_create(name=name, defaults=kw)[0]

        self.ply = material(
            "Baltic birch plywood",
            category="sheet",
            thickness=D("0.125"),
            thickness_unit="in",
            unit="sheet",
            unit_cost=D("18.50"),
            width=D("24"),
            length=D("12"),
            dimension_unit="in",
            vendor=self.edensaw,
        )
        self.acrylic = material(
            "Cast acrylic, clear",
            category="sheet",
            thickness=D("3"),
            thickness_unit="mm",
            unit="sheet",
            unit_cost=D("24.00"),
            width=D("24"),
            length=D("18"),
            dimension_unit="in",
        )
        self.walnut = material(
            "Black walnut",
            category="lumber",
            thickness=D("1"),  # 4/4
            thickness_unit="in",
            unit="board_ft",
            unit_cost=D("14.25"),
            vendor=self.crosscut,
            url="https://example.com/hardwoods/black-walnut-4-4",
        )
        self.maple = material(
            "Hard maple",
            category="lumber",
            thickness=D("2"),  # 8/4
            thickness_unit="in",
            unit="board_ft",
            unit_cost=D("9.80"),
        )
        self.pla = material(
            "PLA filament, black",
            category="filament",
            unit="kg",
            unit_cost=D("22.00"),
            markup=D("50"),
            density=D("1.24"),
            density_unit="g_cm3",
            vendor=self.filament_vendor,
        )
        self.screws = material(
            "Wood screws #8 x 1-1/4", category="hardware", unit="each", unit_cost=D("0.06")
        )
        material("Danish oil", category="finish", unit="l", unit_cost=D("38.00"))
        material("Powder coat, black", category="finish", unit="sq_ft", unit_cost=D("1.25"))
        self.say("6 machines and 8 materials")

    def stock(self):
        """Locations, tracked materials and what is on hand, so jobs draw from stock."""
        from trammel.core import modules
        from trammel.shop.models import MaterialUnit
        from trammel.stock import services as stock
        from trammel.stock.models import Location

        if not modules.is_enabled("stock"):
            return

        def place(name, parent=None):
            found = Location.objects.filter(name=name, parent=parent).first()
            return found or stock.save_location(Location(name=name, parent=parent))

        shop = place("Shop")
        rack = place("Lumber rack", shop)
        cart = place("Sheet goods cart", shop)
        shelf = place("Hardware shelf", shop)
        cabinet = place("Filament cabinet", shop)
        MaterialUnit.objects.get_or_create(
            material=self.screws, unit="box", defaults={"quantity": 1, "stock_quantity": 100}
        )
        MaterialUnit.objects.get_or_create(
            material=self.pla, unit="spool", defaults={"quantity": 1, "stock_quantity": 1}
        )
        today = dt.date.today()
        plan = [
            # material, where, restock at, reorder, [(days ago, quantity, unit, total cost)]
            (
                self.ply,
                cart,
                D("10"),
                D("25"),
                [(120, "20", "", "340.00"), (40, "25", "", "475.00")],
            ),
            (self.acrylic, cart, D("4"), D("10"), [(90, "5", "", "120.00")]),
            (self.walnut, rack, D("20"), D("50"), [(150, "60", "", "825.00")]),
            (self.maple, rack, None, None, [(150, "30", "", "294.00")]),
            (self.pla, cabinet, D("2"), D("5"), [(60, "4", "spool", "84.00")]),
            (self.screws, shelf, D("200"), D("500"), [(200, "5", "box", "27.50")]),
        ]
        for material, where, low, reorder, receipts in plan:
            stock.set_tracking(
                material,
                tracked=True,
                min_quantity=low,
                reorder_quantity=reorder,
                default_location=where,
            )
            for n, (days, qty, unit, total) in enumerate(receipts):
                stock.receive(
                    material,
                    quantity=D(qty),
                    unit=unit,
                    total_cost=D(total),
                    received_on=today - dt.timedelta(days=days),
                    vendor=material.vendor,
                    opening=n == 0,
                    user=self.admin,
                )
        # An offcut of plywood kept as a remnant (FR-STK-5).
        first = self.ply.stock.lots.order_by("received_on").first()
        stock.cut_remnant(first, length=D("12"), width=D("10"), unit="in", user=self.admin)
        self.say("5 stock locations, 6 tracked materials and a remnant")

    def tax(self):
        from trammel.tax.models import Boundary, Jurisdiction, TaxCategory, TaxRate

        TaxCategory.objects.get_or_create(
            name="Retail sale",
            defaults={
                "taxable": True,
                "is_default": True,
                "gross_receipts_classification": "Retailing",
            },
        )
        TaxCategory.objects.get_or_create(
            name="Resale (reseller permit)",
            defaults={"taxable": False, "gross_receipts_classification": "Wholesaling"},
        )
        wa, _ = Jurisdiction.objects.get_or_create(
            code="WA-BO", defaults={"name": "Washington B&O", "level": "state", "region": "WA"}
        )
        for cls, rate in (("Retailing", "0.471"), ("Wholesaling", "0.484")):
            TaxRate.objects.get_or_create(
                jurisdiction=wa,
                kind="gross_receipts",
                classification=cls,
                defaults={"rate": D(rate), "effective_from": dt.date(2020, 1, 1)},
            )
        if not Boundary.objects.filter(
            zip_low__lte="984020000", zip_high__gte="984029999"
        ).exists():
            # No rate files imported: a manual Tacoma rate so invoices can be issued.
            tac, _ = Jurisdiction.objects.get_or_create(code="2717", defaults={"name": "Tacoma"})
            TaxRate.objects.get_or_create(
                jurisdiction=tac,
                kind="collected",
                defaults={"rate": D("10.5"), "effective_from": dt.date(2025, 1, 1)},
            )
            for low, high in (("98402", "98409"), ("98101", "98199"), ("98001", "98099")):
                Boundary.objects.create(
                    zip_low=low + "0000",
                    zip_high=high + "9999",
                    jurisdiction_codes=["2717"],
                    location_code="2717",
                    source="manual",
                )
        self.say("tax categories, B&O rates (and a manual rate if no SST files are loaded)")

    def catalog(self):
        from trammel.catalog.models import Product

        def product(sku, name, kind, price, cost, unit="each"):
            return Product.objects.get_or_create(
                sku=sku,
                defaults={
                    "name": name,
                    "kind": kind,
                    "price": D(price),
                    "cost": D(cost),
                    "cost_override": D(cost),
                    "unit": unit,
                },
            )[0]

        self.board = product("CB-WAL-12", "Walnut cutting board, 12 × 16", "made", "85", "28")
        self.coasters = product("CO-SET-4", "Engraved coaster set (4)", "made", "36", "9")
        product("SIGN-CUST", "Custom engraved sign", "made", "120", "35")
        self.oil = product("FIN-OIL", "Board butter, 4 oz", "resold", "12", "5.50")
        product("DES-HR", "Design time", "service", "75", "0", unit="hr")
        self.say("5 products")
        from trammel.core import modules

        if modules.is_enabled("stock") and not self.board.bom_lines.exists():
            from trammel.shop.models import Material
            from trammel.stock import services as stock
            from trammel.stock.models import BOMLine

            oil = Material.objects.filter(name="Danish oil").first()
            stock.save_bom_line(
                BOMLine(
                    product=self.board, material=self.walnut, quantity=D("1.5"), unit="board_ft"
                )
            )
            if oil:
                stock.save_bom_line(
                    BOMLine(product=self.board, material=oil, quantity=D("30"), unit="ml")
                )
            self.say("a bill of materials for the cutting board")

    def routings(self):
        """The steps it takes to make the cutting board and the coaster set. The
        board's cost is calculated from them and its bill of materials; the coaster
        set keeps a cost set by hand, so the Cost tab shows the two side by side.
        Looks everything up itself, so it can run on its own and again."""
        from trammel.catalog import services as catalog
        from trammel.catalog.models import Product, RoutingStep
        from trammel.core import modules
        from trammel.shop.models import Machine

        board = Product.objects.filter(sku="CB-WAL-12").first()
        coasters = Product.objects.filter(sku="CO-SET-4").first()
        if board is None or board.routing_steps.exists():
            return
        machines = {m.name: m for m in Machine.objects.all()}

        def step(product, name, machine=None, *, setup=0, run=0, hands=0, wait=0, instructions=""):
            return catalog.save_step(
                RoutingStep(
                    product=product,
                    name=name,
                    machine=machines.get(machine) if machine else None,
                    setup_minutes=D(setup),
                    machine_minutes=D(run),
                    labor_minutes=D(hands),
                    wait_hours=D(wait),
                    instructions=instructions,
                )
            )

        mill = step(
            board,
            "Mill and glue up",
            "SawStop table saw",
            setup=20,
            run=6,
            hands=12,
            wait=12,
            instructions="Joint, plane and rip 1-1/2 in strips. Alternate the grain, glue up "
            "and clamp overnight.",
        )
        step(
            board,
            "Flatten and profile",
            "ShopBot Desktop",
            setup=15,
            run=9,
            hands=4,
            instructions="Surface both faces, then cut the outline and the juice groove.",
        )
        step(
            board,
            "Engrave",
            "Epilog Fusion 32",
            setup=10,
            run=8,
            hands=2,
            instructions="Logo on the back, centered 2 in from the bottom edge.",
        )
        finish = step(
            board,
            "Sand and oil",
            setup=5,
            hands=15,
            wait=24,
            instructions="Sand to 220, raise the grain, sand again. Flood with oil and wipe "
            "off after 15 minutes. Let it cure a day before packing.",
        )
        board.batch_size, board.cost_override = 6, None  # calculated from now on
        catalog.save_product(board)
        if modules.is_enabled("stock"):
            from trammel.stock import services as stock

            for line in board.bom_lines.select_related("material"):
                line.step = finish if line.material.category == "finish" else mill
                stock.save_bom_line(line)
        if coasters is not None and not coasters.routing_steps.exists():
            step(
                coasters,
                "Cut and engrave",
                "Epilog Fusion 32",
                setup=10,
                run=6,
                hands=3,
                instructions="Four 4 in rounds from 1/8 in birch; engrave before cutting out.",
            )
            step(coasters, "Finish and pack", setup=5, hands=5)
            coasters.batch_size = 10
            catalog.save_product(coasters)
        board.refresh_from_db()
        self.say(
            f"routings for the cutting board (cost now calculated: {board.cost:.2f}) "
            "and the coaster set"
        )

    def routed_job(self):
        """Six cutting boards for the brewery, made from the board's routing: the
        work order gets its steps with their time planned, and some time logged
        against them, so planned and logged time show side by side."""
        from trammel.accounts.models import User
        from trammel.catalog.models import Product
        from trammel.customers.models import Customer
        from trammel.jobs.models import Job
        from trammel.timetracking import services as time
        from trammel.workorders import services as wos

        title = "Taproom serving boards"
        board = Product.objects.filter(sku="CB-WAL-12").first()
        customer = Customer.objects.filter(name="Foundry Brewing").first()
        if board is None or customer is None or Job.objects.filter(title=title).exists():
            return
        hand = User.objects.filter(email="sam@demo.trammel.test").first() or self.admin
        job = self._job(
            customer,
            title,
            "Six walnut serving boards with the brewery's logo engraved on the back.",
            due=12,
            promised=14,
            tags=["boards"],
        )
        rev = self._quote(job, [("product", {"product": str(board.pk), "quantity": "6"})])
        self._approve(rev, "Dana Price")
        job.refresh_from_db()
        wo = wos.create(job, title="Six walnut serving boards", revision=rev)
        ops = {op.name: op for op in wo.operations.all()}
        mill, profile = ops["Mill and glue up"], ops["Flatten and profile"]
        # Milling ran over its plan (92 minutes hands-on); the CNC is on track.
        time.manual(
            wo,
            kind="labor",
            minutes=D("110"),
            started_at=at(2, 8),
            user=hand,
            operation=mill,
            note="Glue-up took two sessions",
        )
        time.manual(
            wo,
            kind="machine",
            minutes=D("40"),
            started_at=at(2, 13),
            machine=mill.machine,
            operation=mill,
        )
        wos.set_operation(mill, "done", user=hand)
        time.manual(
            wo,
            kind="machine",
            minutes=D("30"),
            started_at=at(1, 9),
            machine=profile.machine,
            operation=profile,
        )
        time.manual(
            wo,
            kind="labor",
            minutes=D("20"),
            started_at=at(1, 9),
            user=hand,
            operation=profile,
        )
        self.say(f"a job for six boards, work order {wo.number} built from the routing")

    def customers(self):
        from trammel.customers.models import Address, Contact, Customer

        def customer(
            name,
            *,
            company="",
            kind="individual",
            phone,
            city,
            postal,
            line1,
            contact=None,
            exempt="",
        ):
            c = Customer.objects.create(
                name=name,
                company=company,
                kind=kind,
                phone=phone,
                email=f"{name.split()[0].lower()}@{MARKER}",
                tax_exempt=bool(exempt),
                tax_exempt_number=exempt,
                created_by=self.admin,
            )
            Address.objects.create(
                customer=c,
                label="Main",
                line1=line1,
                city=city,
                region="WA",
                postal_code=postal,
                is_default_billing=True,
                is_default_shipping=True,
            )
            if contact:
                Contact.objects.create(
                    customer=c,
                    name=contact[0],
                    role=contact[1],
                    email=f"{contact[0].split()[0].lower()}@{MARKER}",
                    is_primary=True,
                )
            audit.record_create(c)
            return c

        self.c_gh = customer(
            "Grace Hollis",
            phone="(253) 555-0101",
            city="Tacoma",
            postal="98403",
            line1="412 N Tacoma Ave",
        )
        self.c_brew = customer(
            "Foundry Brewing",
            company="Foundry Brewing LLC",
            kind="company",
            phone="(253) 555-0177",
            city="Tacoma",
            postal="98402",
            line1="1501 Broadway",
            contact=("Dana Price", "Owner"),
        )
        self.c_cafe = customer(
            "Lantern Café",
            company="Lantern Café",
            kind="company",
            phone="(206) 555-0123",
            city="Seattle",
            postal="98101",
            line1="88 Pike St",
            contact=("Marco Ruiz", "Manager"),
        )
        self.c_maker = customer(
            "Northwest Maker Supply",
            company="Northwest Maker Supply Inc.",
            kind="company",
            phone="(253) 555-0190",
            city="Kent",
            postal="98032",
            line1="20400 84th Ave S",
            contact=("Priya Shah", "Purchasing"),
            exempt="RS-604-555-001",
        )
        self.c_tom = customer(
            "Tom Becker",
            phone="(253) 555-0133",
            city="Tacoma",
            postal="98405",
            line1="2210 S 12th St",
        )
        self.c_ava = customer(
            "Ava Lindqvist",
            phone="(206) 555-0166",
            city="Seattle",
            postal="98103",
            line1="3600 Fremont Ave N",
        )
        self.say("6 customers with addresses and contacts")

    # ------------------------------------------------------------------
    def _job(self, customer, title, scope, *, due, promised=None, tags=(), priority=1):
        from trammel.jobs import services as jobs
        from trammel.jobs.models import Job

        today = timezone.localdate()
        return jobs.create_job(
            Job(
                customer=customer,
                title=title,
                description=scope,
                tags=list(tags),
                due_date=today + dt.timedelta(days=due),
                promised_date=today + dt.timedelta(days=promised) if promised is not None else None,
                target_completion=today + dt.timedelta(days=due - 2),
                priority=priority,
            )
        )

    def _quote(self, job, lines, *, deposit=None, send=True):
        from trammel.quotes import services as quotes
        from trammel.quotes.forms import LINE_FORMS

        rev = quotes.create_quote(job)
        for kind, data in lines:
            if kind == "estimate":
                key, inputs = data
                from trammel.quotes.estimators import ESTIMATORS

                form = ESTIMATORS[key].form_class()(inputs)
                assert form.is_valid(), form.errors
                quotes.save_estimate(quotes.estimate_line(rev, key, form.cleaned_data))
            else:
                form = LINE_FORMS[kind](data)
                assert form.is_valid(), form.errors
                quotes.save_line(form.build(rev))
        if deposit:
            before = audit.snapshot(rev)
            rev.refresh_from_db()
            rev.deposit_kind, rev.deposit_value = "percent", D(deposit)
            rev.fulfillment = "delivery"
            rev.shipping = D("85")
            quotes.update_revision(rev, before=before)
        if send:
            quotes.send(rev, actor=self.admin)
        rev.refresh_from_db()
        return rev

    def _approve(self, rev, name):
        from trammel.quotes import services as quotes

        quotes.approve(
            rev,
            actor=self.admin,
            approved_by_name=name,
            how="email",
            accept_agreement=True,
            user=self.admin,
        )
        rev.refresh_from_db()

    def _pay(self, invoice, amount=None, days_ago=1, method="card"):
        from trammel.billing import services as billing

        invoice.refresh_from_db()
        amount = invoice.balance if amount is None else D(amount)
        billing.record_payment(
            invoice.customer,
            amount=amount,
            method=method,
            received_on=_paid_on(invoice, days_ago),
            reference="demo",
            allocations={invoice: amount},
        )

    def _work(self, job, rev, *, hours, material=None, done=True, note=""):
        from trammel.timetracking import services as time
        from trammel.workorders import services as wos

        job.refresh_from_db()
        wo = wos.create(job, revision=rev)
        time.manual(
            wo,
            kind="labor",
            minutes=D(hours * 60),
            started_at=at(3, 8),
            user=self.hand,
            note="Build",
        )
        if material:
            wos.record_material(
                wo, material=material[0], quantity=D(material[1]), unit="", user=self.hand
            )
        if note:
            wos.add_note(wo, text=note, user=self.hand)
        if done:
            # Steps first: an operation with steps is done once they are.
            for op in wo.operations.order_by("-depth", "position"):
                op.refresh_from_db()
                if op.status == "pending":
                    wos.set_operation(op, "done", user=self.hand)
        wo.refresh_from_db()
        return wo

    def jobs(self):
        from trammel.billing import services as billing
        from trammel.jobs import services as jobs
        from trammel.workorders import services as wos

        ply_sign = (
            "estimate",
            (
                "laser",
                {
                    "description": "Engraved birch sign, 18 × 12 in",
                    "quantity": "1",
                    "material": str(self.ply.pk),
                    "area": "216",
                    "area_unit": "sq_in",
                    "waste_pct": "15",
                    "cut_minutes": "6",
                    "engrave_minutes": "35",
                    "machine": str(self.laser.pk),
                    "labor_minutes": "20",
                    "setup_minutes": "45",
                },
            ),
        )

        # 1. Proposal: just started.
        self._job(
            self.c_ava,
            "Built-in bookshelf",
            "Floor-to-ceiling walnut bookshelf for "
            "a 9 ft alcove; customer is sending measurements.",
            due=45,
            tags=["furniture"],
        )

        # 2. Quoted: sent, waiting on the customer.
        j = self._job(
            self.c_cafe,
            "Menu boards",
            "Three laser-engraved menu boards with hanging hardware.",
            due=21,
            promised=24,
            tags=["laser", "signage"],
        )
        self._quote(
            j,
            [
                ply_sign,
                (
                    "adhoc",
                    {
                        "description": "Hanging hardware kit",
                        "quantity": "3",
                        "unit": "each",
                        "unit_price": "14",
                        "unit_cost": "4",
                    },
                ),
            ],
        )

        # 3. Approved with a 50 % deposit, deposit paid; ready to schedule.
        j = self._job(
            self.c_brew,
            "Taproom tap handles",
            "24 custom tap handles: walnut blanks with engraved logo, 3D-printed ferrules.",
            due=14,
            promised=14,
            tags=["laser", "3d-print"],
            priority=2,
        )
        rev = self._quote(
            j,
            [
                (
                    "estimate",
                    (
                        "print3d",
                        {
                            "description": "Printed ferrules",
                            "quantity": "24",
                            "material": str(self.pla.pk),
                            "grams": "18",
                            "print_hours": "0.75",
                            "machine": str(self.printer.pk),
                            "failure_pct": "10",
                            "post_hours": "0.05",
                            "setup_hours": "0.5",
                        },
                    ),
                ),
                ("material", {"material": str(self.walnut.pk), "quantity": "9"}),
                ("labor", {"description": "Turn, sand and finish handles", "quantity": "10"}),
            ],
            deposit="50",
        )
        self._approve(rev, "Dana Price")
        # Paid online with a card, through Stripe (recorded only; 0.10.0).
        self._paid_online(
            j.invoices.get(kind="deposit"), "stripe", days_ago=2, email=f"dana@{MARKER}"
        )

        # 4. In progress: work order running, waiting on materials.
        j = self._job(
            self.c_gh,
            "Walnut dining table",
            "72 × 38 in walnut dining table with breadboard ends, Danish oil finish.",
            due=4,
            promised=6,
            tags=["furniture"],
            priority=3,
        )
        rev = self._quote(
            j,
            [
                ("material", {"material": str(self.walnut.pk), "quantity": "42"}),
                ("labor", {"description": "Mill, glue up, joinery and finish", "quantity": "28"}),
                (
                    "machine",
                    {
                        "machine": str(self.cnc.pk),
                        "quantity": "1.5",
                        "description": "CNC breadboard mortises",
                    },
                ),
            ],
            deposit="30",
        )
        self._approve(rev, "Grace Hollis")
        self._pay(j.invoices.get(kind="deposit"), days_ago=10, method="check")
        wo = self._work(
            j,
            rev,
            hours=16,
            material=(self.walnut, "38"),
            done=False,
            note="Top glued up and flattened. Breadboard stock needs re-sawing.",
        )
        wos.transition(
            wo, "waiting", actor=self.admin, reason="Second walnut order", waiting_on="materials"
        )

        # 5. Completed and invoiced; invoice overdue.
        j = self._job(
            self.c_tom,
            "Shop sign",
            "Double-sided acrylic shop sign.",
            due=-20,
            tags=["laser", "signage"],
        )
        rev = self._quote(
            j,
            [
                (
                    "estimate",
                    (
                        "laser",
                        {
                            "description": "Acrylic sign, 24 × 18 in, both sides",
                            "quantity": "1",
                            "material": str(self.acrylic.pk),
                            "sheets": "2",
                            "area": "0",
                            "area_unit": "sq_in",
                            "cut_minutes": "12",
                            "engrave_minutes": "50",
                            "machine": str(self.laser.pk),
                            "setup_minutes": "30",
                        },
                    ),
                )
            ],
        )
        self._approve(rev, "Tom Becker")
        wo = self._work(j, rev, hours=2, material=(self.acrylic, "2"))
        wos.transition(wo, "complete", actor=self.admin)
        wos.confirm_materials(wo)
        wos.transition(wo, "closed", actor=self.admin)
        j.refresh_from_db()
        jobs.transition(j, "completed", actor=self.admin)
        inv = billing.create(
            j.customer,
            kind="final",
            job=j,
            invoice_date=timezone.localdate() - dt.timedelta(days=45),
        )
        billing.add_from_quote(inv, rev)
        billing.issue(inv, actor=self.admin)

        # 6. Closed: fully paid, with a reseller (tax exempt) customer.
        j = self._job(
            self.c_maker,
            "Wholesale coaster sets",
            "120 engraved coaster sets for resale.",
            due=-10,
            tags=["laser", "wholesale"],
        )
        rev = self._quote(
            j,
            [
                (
                    "product",
                    {"product": str(self.coasters.pk), "quantity": "120", "discount_pct": "40"},
                )
            ],
        )
        self._approve(rev, "Priya Shah")
        wo = self._work(j, rev, hours=9, material=(self.ply, "30"))
        wos.transition(wo, "complete", actor=self.admin)
        wos.confirm_materials(wo)
        wos.transition(wo, "closed", actor=self.admin)
        j.refresh_from_db()
        jobs.transition(j, "completed", actor=self.admin)
        inv = billing.create(
            j.customer,
            kind="final",
            job=j,
            invoice_date=timezone.localdate() - dt.timedelta(days=6),
        )
        billing.add_from_quote(inv, rev)
        inv = billing.issue(inv, actor=self.admin)
        # Paid online through PayPal (recorded only; 0.10.1).
        self._paid_online(inv, "paypal", days_ago=3, email=f"priya@{MARKER}")
        jobs.transition(j, "closed", actor=self.admin)

        # 7. On hold.
        j = self._job(
            self.c_brew, "Beer flight paddles", "40 maple flight paddles.", due=30, tags=["cnc"]
        )
        self._quote(
            j,
            [
                ("material", {"material": str(self.maple.pk), "quantity": "14"}),
                ("machine", {"machine": str(self.cnc.pk), "quantity": "3"}),
            ],
            send=False,
        )
        jobs.transition(j, "on_hold", actor=self.admin, reason="Waiting on final logo artwork")

        # 8. Internal: a shop improvement, no quote or invoice, with sub-operations.
        from trammel.customers.models import Customer

        j = self._job(
            Customer.internal(),
            "Outfeed table for the table saw",
            "Mobile outfeed table at saw height, with storage for jigs underneath.",
            due=20,
            tags=["shop"],
            priority=0,
        )
        jobs.transition(j, "approved", actor=self.admin)
        wo = wos.create(j, title="Build the outfeed table")
        case = wos.add_operation(wo, name="Case")
        cut = wos.add_operation(wo, name="Cut the plywood panels", parent=case)
        wos.add_operation(wo, name="Assemble and square the case", parent=case)
        top = wos.add_operation(wo, name="Top")
        wos.add_operation(wo, name="Laminate the top", parent=top)
        wos.add_operation(wo, name="Rout the miter slots", parent=top)
        wos.add_operation(wo, name="Casters and finish")
        wos.set_operation(cut, "done", user=self.hand)
        self.say(
            "8 jobs across the lifecycle, with quotes, work orders, time, materials, "
            "deposits and invoices, and one internal shop job"
        )

    def purchasing(self):
        """Purchase orders: one received, one on order (part of it for a job), a draft."""
        from trammel.core import modules
        from trammel.purchasing import services as purchasing
        from trammel.purchasing.models import POLine
        from trammel.workorders.models import WorkOrder

        if not modules.is_enabled("purchasing"):
            return
        today = dt.date.today()

        def order(vendor, lines, **fields):
            po = purchasing.create_order(vendor, **fields)
            for material, qty, unit, price, *rest in lines:
                purchasing.save_line(
                    POLine(
                        order=po,
                        material=material,
                        description="" if material else rest[0],
                        quantity=D(qty),
                        unit=unit,
                        unit_price=D(price),
                        work_order=rest[1] if len(rest) > 1 else None,
                    )
                )
            return po

        walnut = order(
            self.crosscut, [(self.walnut, "20", "board_ft", "14.00")], shipping=D("35.00")
        )
        purchasing.place(walnut, actor=self.admin, ordered_on=today - dt.timedelta(days=12))
        for line in walnut.lines.all():
            purchasing.receive(
                line,
                quantity=line.quantity,
                received_on=today - dt.timedelta(days=5),
                user=self.admin,
            )
        waiting = WorkOrder.objects.filter(status="waiting").first()
        ply = order(
            self.edensaw,
            [
                (self.ply, "10", "sheet", "18.75"),
                (None, "4", "each", "6.50", "Brass butt hinges, 2 in", waiting),
            ],
            tax=D("18.40"),
            shipping=D("22.00"),
            expected_on=today + dt.timedelta(days=3),
            vendor_reference="ES-44817",
        )
        purchasing.place(ply, actor=self.admin, ordered_on=today - dt.timedelta(days=2))
        order(self.filament_vendor, [(self.pla, "5", "spool", "21.50")])
        self.say("3 purchase orders: received, on order (partly for a job) and a draft")

    PORTAL_MARK = "Logo for the tap handles"

    def portal(self):
        """The customer portal (0.9.x): customers who can sign in, files they sent
        waiting for review (one already accepted) and an update shared from a
        work order. Online payments are switched on (with no provider yet; the
        jobs step records two invoices paid through Stripe and PayPal). Adds to
        an instance already holding demo data (``--only portal``) as well as to
        a fresh one."""
        from django.core.files.uploadedfile import SimpleUploadedFile

        from trammel.core import modules
        from trammel.customers.models import Customer
        from trammel.jobs.models import Job
        from trammel.portal import services as portal
        from trammel.portal import uploads
        from trammel.portal.models import PortalSettings, Upload
        from trammel.workorders import services as wos
        from trammel.workorders.models import WorkOrder

        if Upload.objects.filter(note=self.PORTAL_MARK).exists():
            self.say("portal and online payments: already there")
            return
        for key in ("portal", "payments"):
            if not modules.is_enabled(key):
                modules.set_enabled(key, True)
        settings_row = PortalSettings.load()
        if not settings_row.uploads_enabled:
            settings_row.uploads_enabled = True
            settings_row.save()

        def demo(name):
            return Customer.objects.get(name=name, email__endswith=MARKER)

        brew, grace = demo("Foundry Brewing"), demo("Grace Hollis")
        cafe, ava = demo("Lantern Café"), demo("Ava Lindqvist")
        for customer in (brew, grace, cafe, ava):
            portal.set_access(customer, True, user=self.admin)

        def visitor(customer, name, email):
            return portal.Visitor(
                customer=customer, email=email, name=name, actor=portal._actor(customer, name)
            )

        def job(customer, title):
            return Job.objects.get(customer=customer, title=title)

        taps = job(brew, "Taproom tap handles")
        uploads.send(
            visitor(brew, "Dana Price", f"dana@{MARKER}"),
            [SimpleUploadedFile("foundry-logo-final.png", _sketch("logo"), "image/png")],
            job=taps,
            note=self.PORTAL_MARK,
            ip="203.0.113.24",
        )
        shelf = job(ava, "Built-in bookshelf")
        uploads.send(
            visitor(ava, "Ava Lindqvist", f"ava@{MARKER}"),
            [SimpleUploadedFile("alcove-measurements.png", _sketch("alcove"), "image/png")],
            job=shelf,
            note="The alcove, measured top to bottom. The baseboard comes off.",
            ip="198.51.100.7",
        )
        table = job(grace, "Walnut dining table")
        made, _ = uploads.send(
            visitor(grace, "Grace Hollis", f"grace@{MARKER}"),
            [SimpleUploadedFile("breadboard-reference.png", _sketch("table"), "image/png")],
            job=table,
            note="The breadboard ends I liked.",
            ip="198.51.100.31",
        )
        uploads.accept(
            made[0], target=table, title="Breadboard end reference", shared=True, user=self.admin
        )
        wo = WorkOrder.objects.filter(job=table).first()
        if wo is not None:
            wos.add_note(
                wo,
                text="The top is glued up and flattened. Breadboard ends go on next week.",
                user=self.hand,
                shared=True,
            )
        self.say(
            "portal access for 4 customers, 3 files sent (2 waiting for review) and a shared update"
        )

    def _paid_online(self, invoice, provider, *, days_ago, email):
        """An online payment for the invoice's balance, recorded through the same
        service as one Stripe or PayPal reports, as if it had (no call goes to
        either; marked as test mode)."""
        import uuid

        from trammel.payments import services as payments
        from trammel.payments.models import OnlinePayment

        token = uuid.uuid4().hex[:16].upper()
        session = (
            f"cs_demo_{token.lower()}" if provider == "stripe" else f"paypal:INV2-DEMO-{token}"
        )
        online = OnlinePayment.objects.create(
            provider=provider,
            session_id=session,
            invoice=invoice,
            amount=invoice.balance,
            currency=payments.currency(),
            reference=f"pi_demo_{token.lower()}" if provider == "stripe" else f"8DEMO{token[:12]}",
            email=email,
            paid_at=timezone.make_aware(
                dt.datetime.combine(_paid_on(invoice, days_ago), dt.time(19, 42))
            ),
            test_mode=True,
        )
        payments.record(online)

    def direct_sale(self):
        from trammel.billing import services as billing

        inv = billing.create(self.c_gh, kind="direct_sale")
        billing.add_line(
            inv,
            description=self.board.name,
            quantity=1,
            unit_price=self.board.price,
            product=self.board,
            category="product",
        )
        billing.add_line(
            inv,
            description=self.oil.name,
            quantity=2,
            unit_price=self.oil.price,
            product=self.oil,
            category="product",
        )
        inv.fulfillment = "pickup"
        inv.save()
        inv = billing.issue(inv, actor=SYSTEM)
        self._pay(inv, days_ago=0, method="cash")
        self.say("1 counter sale, paid in cash")

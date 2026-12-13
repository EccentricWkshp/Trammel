"""Files: drawings, photos, DXF, LightBurn, STL/3MF, G-code (FR-DOC-1..8).

* `Blob` — stored bytes, one row per distinct SHA-256 (deduplication).
* `Document` — a logical file with a revision history (FR-DOC-3).
* `DocumentRevision` — one uploaded version; append-only.
* `Attachment` — links a document to any record; detaching is not deleting.
"""

from __future__ import annotations

from django.conf import settings
from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.db import models
from django.utils import timezone

from trammel.core.models import AppendOnlyModel, BaseModel, uuid7


class Blob(models.Model):
    class Thumb(models.TextChoices):
        NONE = "none", "Not applicable"
        PENDING = "pending", "Pending"
        READY = "ready", "Ready"
        FAILED = "failed", "Failed"

    id = models.UUIDField(primary_key=True, default=uuid7, editable=False)
    sha256 = models.CharField(max_length=64, unique=True)
    size = models.BigIntegerField()
    mime = models.CharField(max_length=100)
    kind = models.CharField(max_length=16)
    path = models.CharField(max_length=200)
    thumbnail = models.CharField(max_length=200, blank=True)
    thumb_state = models.CharField(max_length=8, choices=Thumb.choices, default=Thumb.NONE)
    #: A 3D model's mesh for the viewer (meshes.py), under the media root.
    mesh = models.CharField(max_length=200, blank=True)
    #: A 3D model's measurements: size, area and volume in millimeters, whether
    #: it's a closed solid, its unit and counts (meshes.prepare).
    model = models.JSONField(null=True, blank=True)
    #: A sheet metal part's flat pattern (unfold.py, 0.11.2), gzipped JSON
    #: under the media root, laid out for a K-factor on demand (flat.py).
    flat = models.CharField(max_length=200, blank=True)
    #: A flat DXF drawing's measurements for cutting (drawing.py, 0.12.1): cut
    #: length, pierces, outlines, area and size in mm, or {"error": …}. Made
    #: the first time an estimate asks.
    drawing = models.JSONField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    def __str__(self) -> str:
        return self.sha256[:12]

    @property
    def is_previewable_inline(self) -> bool:
        """Whether a browser shows the file itself: a PDF (an Illustrator file
        saved with PDF content too), an SVG, or a JPEG, PNG and the like; not a
        TIFF, Photoshop or HEIC picture, which opens as its preview instead."""
        from .sniff import BROWSER_IMAGES

        if self.kind == "image":
            return self.mime in BROWSER_IMAGES
        return self.kind == "svg" or self.mime == "application/pdf"


class DocumentType(BaseModel):
    """What a file is for: a customer sketch, a laser file, a receipt.

    Types are the shop's own list. The defaults are created once (files/seed.py)
    and are then the admin's to rename, reorder or switch off.
    """

    name = models.CharField(max_length=80)
    #: Stable key for the defaults, so seeding never adds a second copy.
    slug = models.SlugField(max_length=40, editable=False)
    description = models.CharField(max_length=200, blank=True)
    extensions = models.CharField(
        max_length=200,
        blank=True,
        help_text="File extensions that suggest this type on upload, comma-separated "
        "(for example: dxf, svg, lbrn2).",
    )
    show_on_traveler = models.BooleanField(
        "show on travelers",
        default=False,
        help_text="List files of this type on printed work order travelers.",
    )
    position = models.PositiveSmallIntegerField(
        default=100, help_text="Lower numbers are listed first."
    )
    is_active = models.BooleanField(
        "in use", default=True, help_text="Switched off, it is no longer offered for new files."
    )

    class Meta:
        ordering = ["position", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["slug"], condition=models.Q(deleted_at=None), name="document_type_slug"
            ),
            models.UniqueConstraint(
                models.functions.Lower("name"),
                condition=models.Q(deleted_at=None),
                name="document_type_name",
                violation_error_message="There is already a type with this name.",
            ),
        ]

    def __str__(self) -> str:
        return self.name

    def get_absolute_url(self) -> str:
        from django.urls import reverse

        return reverse("files:type_edit", args=[self.pk])

    def extension_list(self) -> list[str]:
        return [e.strip().lstrip(".").lower() for e in self.extensions.split(",") if e.strip()]

    @classmethod
    def suggest(cls, filename: str) -> DocumentType | None:
        """The first type in use whose extensions include the file's."""
        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if not ext:
            return None
        return next(
            (t for t in cls.objects.filter(is_active=True) if ext in t.extension_list()), None
        )


class Document(BaseModel):
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    doc_type = models.ForeignKey(
        DocumentType,
        verbose_name="type",
        null=True,
        blank=True,
        on_delete=models.PROTECT,
        related_name="documents",
    )
    current = models.ForeignKey(
        "DocumentRevision", null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )
    #: A sheet metal part's material, chosen on its flat pattern when more
    #: than one of the shop's materials is its thickness (0.11.2); its
    #: K-factor lays the pattern out.
    sheet_material = models.ForeignKey(
        "shop.Material", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    #: A sheet metal part's flat pattern prints on travelers of the jobs and
    #: work orders it's attached to, unless unticked on its flat pattern page.
    flat_on_traveler = models.BooleanField(default=True)

    class Meta:
        ordering = ["title"]

    def __str__(self) -> str:
        return self.title

    @property
    def revision_count(self) -> int:
        return self.revisions.count()


class DocumentRevision(AppendOnlyModel):
    document = models.ForeignKey(Document, on_delete=models.CASCADE, related_name="revisions")
    number = models.PositiveIntegerField()
    blob = models.ForeignKey(Blob, on_delete=models.PROTECT, related_name="revisions")
    original_name = models.CharField(max_length=255)
    note = models.CharField(max_length=300, blank=True)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name="+"
    )

    class Meta:
        ordering = ["-number"]
        constraints = [
            models.UniqueConstraint(fields=["document", "number"], name="unique_revision_number")
        ]

    def __str__(self) -> str:
        return f"{self.document} r{self.number}"


class ShopDocument(models.Model):
    """One of the shop's own documents, kept in a named slot: its resale certificate.

    A new copy is the slot document's next revision, so earlier ones stay on record.
    """

    RESALE_CERTIFICATE = "resale_certificate"

    key = models.CharField(max_length=40, primary_key=True)
    document = models.ForeignKey(Document, on_delete=models.PROTECT, related_name="+")
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return self.key


class Attachment(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid7, editable=False)
    document = models.ForeignKey(Document, on_delete=models.CASCADE, related_name="attachments")
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id = models.UUIDField()
    target = GenericForeignKey("content_type", "object_id")
    #: Visible to the customer in the portal (FR-PRT-4). Nothing is by default.
    shared_with_customer = models.BooleanField(default=False)
    created_at = models.DateTimeField(default=timezone.now)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )

    class Meta:
        ordering = ["created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["document", "content_type", "object_id"], name="unique_attachment"
            )
        ]
        indexes = [models.Index(fields=["content_type", "object_id"])]

    def __str__(self) -> str:
        return f"{self.document} → {self.content_type.model} {self.object_id}"

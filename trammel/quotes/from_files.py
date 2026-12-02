"""An estimate filled in from a file (0.12.1): the estimate pages of quotes and
rough estimates offer the files attached to them (and to a quote's job) that an
estimator can take numbers from, and fill its form from the one chosen. Every
number stays editable; nothing is kept but the numbers."""

from __future__ import annotations

from dataclasses import dataclass, field

from trammel.core import access, modules


@dataclass
class FromFile:
    #: Files that could fill the form in (documents).
    files: list = field(default_factory=list)
    #: The one chosen, measured, and what it filled in.
    takeoff: object = None
    initial: dict | None = None
    #: Why the chosen file gave nothing.
    problem: str = ""


def offer(request, estimator, *targets) -> FromFile:
    """The files on `targets` this estimator can take numbers from, and the
    form's values from the one in ?file=."""
    out = FromFile()
    if not (
        estimator.takes_files
        and modules.is_enabled("files")
        and access.has_perm(request.actor, "files.view")
    ):
        return out
    from trammel.files import takeoff
    from trammel.shop.models import default_dimension_unit

    out.files = takeoff.candidates(*targets)
    chosen = request.GET.get("file")
    if not chosen or request.method == "POST":
        return out
    document = next((d for d in out.files if str(d.pk) == chosen), None)
    if document is None:
        return out
    t = takeoff.take(document, default_dimension_unit())
    out.takeoff = t
    if t is None or (t.notes and not t.blank and not t.surface):
        out.problem = t.notes[0] if t and t.notes else "This file gave nothing to measure."
        return out
    values = estimator.from_file(t)
    if not values:
        out.problem = f"{estimator.name} takes nothing from a {t.source}."
        return out
    out.initial = {"description": _plain(document.title), **values}
    return out


def _plain(title: str) -> str:
    """A file's title without its extension: "shelf-bracket.step" is "shelf-bracket"."""
    stem, dot, extension = title.rpartition(".")
    return stem if dot and stem and 0 < len(extension) <= 5 and " " not in extension else title

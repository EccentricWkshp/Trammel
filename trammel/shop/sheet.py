"""Sheet metal (0.11.2): the material, and so the K-factor, for a part of a
given thickness. A material's thickness is a number in its dimension unit
(0.11.4; free text before).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

#: When no material of a part's thickness has a K-factor: a common one for
#: mild steel in an air bend, and what Fusion starts with.
DEFAULT_K = Decimal("0.44")

#: A material matches a part this close in thickness: a share of it, or this
#: many mm for thin sheet.
MATCH_SHARE = 0.015
MATCH_MM = 0.02


def matches(material_mm: float | None, part_mm: float) -> bool:
    if material_mm is None:
        return False
    return abs(material_mm - part_mm) <= max(MATCH_MM, part_mm * MATCH_SHARE)


@dataclass
class Choice:
    """The K-factor for a part, and where it came from."""

    k_factor: Decimal
    material: object | None = None
    #: Materials of the part's thickness with a K-factor (any can be chosen).
    options: list = field(default_factory=list)
    #: Materials of the part's thickness without one (worth setting).
    without_k: list = field(default_factory=list)


def choose(thickness: float, chosen=None) -> Choice:
    """The K-factor for a part this thickness (mm): from the material chosen for
    it if that's still its thickness, else the only (or first) active material
    its thickness with a K-factor, else DEFAULT_K."""
    from .models import Material

    options, without = [], []
    materials = Material.objects.filter(is_active=True, thickness__isnull=False)
    for material in materials.order_by("name"):
        if not matches(material.thickness_mm, thickness):
            continue
        (options if material.k_factor is not None else without).append(material)
    pick = None
    if chosen is not None and any(m.pk == chosen.pk for m in options):
        pick = chosen
    elif options:
        pick = options[0]
    return Choice(pick.k_factor if pick else DEFAULT_K, pick, options, without)

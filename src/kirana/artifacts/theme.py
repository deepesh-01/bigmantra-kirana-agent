"""Template loading and font resolution.

Templates are TOML files in ``artifacts/templates/``, not f-strings in Python.
That is the whole reason the "branded invoice" stretch goal is a one-argument
change: ``invoice_branded.toml`` differs from ``invoice.toml`` only in the
colour block and the copy marks, and no rendering code knows the difference.

Font resolution deserves a note. The 14 standard PDF fonts have no U+20B9 (₹)
glyph — Helvetica would print a blank box in every money column, on an Indian
invoice. DejaVu Sans has the glyph and ships inside matplotlib, which is
already a hard dependency of this project, so there is nothing extra to
install and nothing to vendor. If it somehow cannot be found we fall back to
Helvetica *and say so*, rather than silently printing boxes.
"""

from __future__ import annotations

import tomllib
from functools import lru_cache
from pathlib import Path
from typing import Any

__all__ = [
    "FONT_BOLD",
    "FONT_REGULAR",
    "TemplateNotFound",
    "ensure_pdf_fonts",
    "load_template",
    "template_path",
]

TEMPLATE_DIR = Path(__file__).with_name("templates")

FONT_REGULAR = "KiranaSans"
FONT_BOLD = "KiranaSans-Bold"

_FALLBACK_REGULAR = "Helvetica"
_FALLBACK_BOLD = "Helvetica-Bold"


class TemplateNotFound(FileNotFoundError):
    """A named template does not exist. Lists what does, because a typo is likely."""


def template_path(name: str) -> Path:
    """Resolve a template name to a file. ``'plain'`` and ``'branded'`` are aliases."""
    candidates = [name, f"invoice_{name}", f"{name}"]
    if name == "plain":
        candidates.insert(0, "invoice")
    for stem in candidates:
        path = TEMPLATE_DIR / f"{stem}.toml"
        if path.exists():
            return path
    available = sorted(p.stem for p in TEMPLATE_DIR.glob("*.toml"))
    raise TemplateNotFound(f"no template named {name!r}; available: {available}")


@lru_cache(maxsize=8)
def _load(path: str) -> dict[str, Any]:
    with open(path, "rb") as handle:
        return tomllib.load(handle)


def load_template(name: str) -> dict[str, Any]:
    """Parse a template. Cached, because rendering thirty invoices should not
    re-read the same file thirty times, and the files are read-only at runtime."""
    return _load(str(template_path(name)))


# ---------------------------------------------------------------------------
# fonts
# ---------------------------------------------------------------------------


def _dejavu_dir() -> Path | None:
    try:
        import matplotlib
    except ImportError:  # pragma: no cover - matplotlib is a hard dependency
        return None
    path = Path(matplotlib.get_data_path()) / "fonts" / "ttf"
    return path if (path / "DejaVuSans.ttf").exists() else None


@lru_cache(maxsize=1)
def ensure_pdf_fonts() -> tuple[str, str, bool]:
    """Register the invoice font with ReportLab. Returns ``(regular, bold, has_rupee)``.

    Idempotent — ReportLab's font registry is global and process-wide, so this
    is cached rather than guarded with a try/except on re-registration.
    """
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont

    if FONT_REGULAR in pdfmetrics.getRegisteredFontNames():
        return FONT_REGULAR, FONT_BOLD, True

    directory = _dejavu_dir()
    if directory is None:  # pragma: no cover - only on a broken matplotlib install
        return _FALLBACK_REGULAR, _FALLBACK_BOLD, False

    pdfmetrics.registerFont(TTFont(FONT_REGULAR, str(directory / "DejaVuSans.ttf")))
    pdfmetrics.registerFont(TTFont(FONT_BOLD, str(directory / "DejaVuSans-Bold.ttf")))
    pdfmetrics.registerFontFamily(FONT_REGULAR, normal=FONT_REGULAR, bold=FONT_BOLD,
                                  italic=FONT_REGULAR, boldItalic=FONT_BOLD)
    return FONT_REGULAR, FONT_BOLD, True
